"""High-throughput PyTorch/GPU NNUE trainer for Trapdoor Chess (.tdat shards).

Architecture (ply-bucketed SCReLU, matches TrapdoorAcc / TrapdoorNNUE perspective indexing):
  768 -> L1 (white & black shared EmbeddingBag) -> concat [stm, opp] (2*L1)
      -> SCReLU: clamp(x, 0, 1)^2 -> bucketed linear head (24 buckets for predrop, 1 for postdrop)

Performance features:
  - Multi-directory & recursive .tdat shard discovery (--data box1 box2 ... or parent dir)
  - Zero-sync fixed-width (B, 32) PyTorch/GPU .tdat unpacker (no nonzero(), no host syncs)
  - Automatic GPU-resident dataset storage (fits 80M-150M+ raw 32B records directly in VRAM)
  - Pinned-memory background prefetcher fallback when dataset exceeds VRAM
  - 0-d GPU tensor loss accumulation (single .item() sync per epoch)

Quantized C++ inference formula (magic = "TDNN0001"):
  sum_q = sum_i( clamp(acc_q[i], 0, QA)^2 * out_w_q[b, i] ) + out_b_q[b]   (int64)
  cp_stm = sum_q * SCALE / (QA * QA * QB)

Examples:
  # Verify NumPy + PyTorch fixed-width unpackers & EmbeddingBag parity:
  python trapdoor/train_nnue.py --selftest shards

  # Train Gen 1/2 Moves 1-12 (Before) NNUE across 1 or more box directories:
  python trapdoor/train_nnue.py --data b1 b2 b3 --target predrop --hidden 256 --epochs 30 \\
      --batch-size 16384 --wdl-weight 0.5 --export-bin before_nnue.bin

Validation is the last 2% of every shard (whole unseen games). The eval->WDL scale is fitted
from the data (--scale auto) and written to the .bin header, so engine centipawns stay consistent.
"""
import argparse
from pathlib import Path
import queue
import struct
import sys
import threading
import time

import numpy as np

RECORD_SIZE = 32
QA = 255
QB = 128  # |out_w_q| must stay <= 127 so the engine can use the fast 16-bit SCReLU dot product
SCALE = 400  # default only; train() fits the real eval->WDL scale unless --scale is given
MAGIC = b"TDNN0001"


def _discover_tdat_files(data_paths):
    if isinstance(data_paths, (str, Path)):
        paths = [Path(data_paths)]
    else:
        paths = [Path(p) for p in data_paths]
    files = []
    seen = set()
    for p in paths:
        if p.is_dir():
            found = sorted(p.rglob("*.tdat"))
        elif p.exists():
            found = [p]
        else:
            raise FileNotFoundError(f"Data path not found: {p}")
        for f in found:
            key = f.resolve()
            if key not in seen:
                seen.add(key)
                files.append(f)
    if not files:
        raise FileNotFoundError(f"No .tdat files found at {paths}")
    return files


def load_raw_records(data_paths, target="predrop", max_samples=None):
    """Load/filter raw uint8 (N, 32) records from .tdat file(s)/dir(s) recursively."""
    files = _discover_tdat_files(data_paths)
    chunks = []
    total = 0
    for f in files:
        size = f.stat().st_size
        if size % RECORD_SIZE != 0:
            raise ValueError(f"{f} size ({size}) is not a multiple of {RECORD_SIZE}")
        arr = np.fromfile(str(f), dtype=np.uint8).reshape(-1, RECORD_SIZE)
        left = arr[:, 27]
        if target == "predrop":
            arr = arr[left > 0]
        elif target == "postdrop":
            arr = arr[left == 0]
        elif target != "all":
            raise ValueError(f"Unknown target: {target}")
        if len(arr) == 0:
            continue
        chunks.append(arr)
        total += len(arr)
        if max_samples is not None and total >= max_samples:
            break

    if not chunks:
        raise ValueError(f"No samples matched target={target!r} in {data_paths}")
    raw = chunks[0] if len(chunks) == 1 else np.concatenate(chunks, axis=0)
    del chunks
    if max_samples is not None and len(raw) > max_samples:
        raw = raw[:max_samples]
    return raw


def _filter_target(arr, target):
    left = arr[:, 27]
    if target == "predrop":
        return arr[left > 0]
    if target == "postdrop":
        return arr[left == 0]
    if target != "all":
        raise ValueError(f"Unknown target: {target}")
    return arr


def load_split_records(data_paths, target="predrop", val_frac=0.02, max_samples=None):
    """Split by games, not positions: the last val_frac of every shard is validation.

    Shards are written game by game, so a contiguous tail holds whole games (at most one
    game per shard straddles the cut). A random position split leaks: positions from the
    same game land in both sets and the validation loss looks much better than it is.
    """
    files = _discover_tdat_files(data_paths)
    trn_chunks, val_chunks = [], []
    total = 0
    for f in files:
        size = f.stat().st_size
        if size % RECORD_SIZE != 0:
            raise ValueError(f"{f} size ({size}) is not a multiple of {RECORD_SIZE}")
        arr = _filter_target(np.fromfile(str(f), dtype=np.uint8).reshape(-1, RECORD_SIZE), target)
        if max_samples is not None:
            arr = arr[: max(0, max_samples - total)]
        if len(arr) < 2:
            continue
        n_val = max(1, int(round(len(arr) * val_frac)))
        trn_chunks.append(arr[:-n_val])
        val_chunks.append(arr[-n_val:])
        total += len(arr)
        if max_samples is not None and total >= max_samples:
            break
    if not trn_chunks:
        raise ValueError(f"No samples matched target={target!r} in {data_paths}")
    trn = np.ascontiguousarray(np.concatenate(trn_chunks))
    val = np.ascontiguousarray(np.concatenate(val_chunks))
    return trn, val, len(files)


def fit_wdl_scale(raw, n=2_000_000, seed=0):
    """Scale s minimising MSE(sigmoid(score/s), result); makes the score and WDL targets agree."""
    rng = np.random.default_rng(seed)
    if len(raw) > n:
        raw = raw[rng.choice(len(raw), size=n, replace=False)]
    score = raw[:, 24:26].copy().view("<i2").reshape(-1).astype(np.float64)
    result = raw[:, 28].astype(np.float64) * 0.5
    keep = np.abs(score) < 3000  # mate/TB scores carry no scale information
    score, result = score[keep], result[keep]
    best = None
    for s in range(50, 1001, 5):
        p = 1.0 / (1.0 + np.exp(-score / s))
        mse = float(np.mean((p - result) ** 2))
        if best is None or mse < best[1]:
            best = (s, mse)
    p400 = 1.0 / (1.0 + np.exp(-score / 400.0))
    return best[0], best[1], float(np.mean((p400 - result) ** 2))


def unpack_tdat_batch(raw, target="predrop", six_buckets=4):
    """Vectorized NumPy decoder: (B, 32) uint8 -> variable-length EmbeddingBag inputs + targets."""
    b_size = raw.shape[0]
    occ_bits = np.unpackbits(raw[:, 0:8], axis=1, bitorder="little")  # (B, 64)
    row_idx, sq_idx = np.nonzero(occ_bits)
    counts = occ_bits.sum(axis=1, dtype=np.int64)
    offsets = np.empty(b_size, dtype=np.int64)
    offsets[0] = 0
    if b_size > 1:
        np.cumsum(counts[:-1], out=offsets[1:])

    # Piece ordinal within each sample (0..count-1) matching LSB bit order of occ
    local_idx = np.arange(row_idx.shape[0], dtype=np.int64) - np.repeat(offsets, counts)
    nib_bytes = raw[row_idx, 8 + (local_idx >> 1)]
    nib = np.where((local_idx & 1) == 0, nib_bytes & 0x0F, (nib_bytes >> 4) & 0x0F).astype(np.int64)

    sq_idx = sq_idx.astype(np.int64)
    w_feats = nib * 64 + sq_idx
    b_feats = ((nib + 6) % 12) * 64 + (sq_idx ^ 56)

    score_cp = raw[:, 24:26].copy().view("<i2").reshape(-1).astype(np.float32)
    stm = raw[:, 26].astype(np.float32)
    left = raw[:, 27].astype(np.int64)
    wdl = raw[:, 28].astype(np.float32)

    if target == "predrop":
        bucket = np.clip(left - 1, 0, 23)
    elif target == "postdrop":
        if six_buckets > 1:
            bucket = np.clip(((counts - 2) * six_buckets) // 30, 0, six_buckets - 1)
        else:
            bucket = np.zeros(b_size, dtype=np.int64)
    else:
        bucket = np.clip(left, 0, 24)

    return {
        "w_feats": w_feats,
        "b_feats": b_feats,
        "offsets": offsets,
        "counts": counts,
        "stm": stm,
        "bucket": bucket,
        "score_cp": score_cp,
        "wdl": wdl,
    }


class TdatUnpacker:
    """Zero-sync fixed-width (B, 32) PyTorch/GPU .tdat unpacker (padding_idx=768)."""

    def __init__(self, device, target="predrop", six_buckets=4):
        import torch

        self.device = device
        self.target = target
        self.six_buckets = six_buckets
        self.bit_shifts = torch.arange(8, device=device, dtype=torch.uint8)
        self.sq_arange = torch.arange(64, device=device, dtype=torch.int64)
        self.pos_arange = torch.arange(32, device=device, dtype=torch.int64)

    def unpack(self, raw_u8, hflip=False):
        import torch

        b_size = raw_u8.shape[0]
        occ_bits = ((raw_u8[:, 0:8].unsqueeze(2) >> self.bit_shifts) & 1).reshape(b_size, 64)
        occ_bool = occ_bits.bool()
        counts = occ_bits.sum(dim=1, dtype=torch.int64)
        local_idx = occ_bits.to(torch.int64).cumsum(dim=1) - 1
        slot = torch.where(occ_bool, local_idx.clamp(0, 31), 32)

        sq_buf = torch.zeros((b_size, 33), dtype=torch.int64, device=self.device)
        sq_buf.scatter_(1, slot, self.sq_arange.unsqueeze(0).expand(b_size, 64))
        sq32 = sq_buf[:, :32]

        if hflip:
            if self.target == "postdrop":
                can_flip = torch.ones(b_size, dtype=torch.bool, device=self.device)
            else:
                # Exact horizontal symmetry whenever neither side has castling rights (phase bit 1 == 0)
                can_flip = (raw_u8[:, 29] & 2) == 0
            do_flip = can_flip & (torch.rand(b_size, device=self.device) < 0.5)
            sq32 = torch.where(do_flip.unsqueeze(1), sq32 ^ 7, sq32)

        pcs = raw_u8[:, 8:24]
        nibs32 = torch.stack((pcs & 0x0F, (pcs >> 4) & 0x0F), dim=2).reshape(b_size, 32).to(torch.int64)
        valid = self.pos_arange.unsqueeze(0) < counts.unsqueeze(1)
        w_feats32 = torch.where(valid, nibs32 * 64 + sq32, 768)
        b_feats32 = torch.where(valid, ((nibs32 + 6) % 12) * 64 + (sq32 ^ 56), 768)

        score_u16 = raw_u8[:, 24].to(torch.int32) | (raw_u8[:, 25].to(torch.int32) << 8)
        score_cp = torch.where(score_u16 >= 32768, score_u16 - 65536, score_u16).to(torch.float32)
        stm = raw_u8[:, 26].to(torch.float32)
        left = raw_u8[:, 27].to(torch.int64)
        wdl = raw_u8[:, 28].to(torch.float32)

        if self.target == "predrop":
            bucket = (left - 1).clamp(0, 23)
        elif self.target == "postdrop":
            if self.six_buckets > 1:
                bucket = torch.div((counts - 2) * self.six_buckets, 30, rounding_mode="floor").clamp(
                    0, self.six_buckets - 1
                )
            else:
                bucket = torch.zeros(b_size, dtype=torch.int64, device=self.device)
        else:
            bucket = left.clamp(0, 24)

        return w_feats32, b_feats32, counts, stm, bucket, score_cp, wdl


def _make_model(hidden=256, num_buckets=24):
    import torch
    import torch.nn as nn

    class TrapdoorNNUE(nn.Module):
        def __init__(self, hidden_dim=256, n_buckets=24):
            super().__init__()
            self.hidden = hidden_dim
            self.num_buckets = n_buckets
            self.ft = nn.EmbeddingBag(769, hidden_dim, mode="sum", padding_idx=768)
            self.ft_bias = nn.Parameter(torch.zeros(hidden_dim))
            # Factorized output head: every bucket inherits shared chess knowledge and
            # specializes smoothly via delta, preventing sparse/empty opening buckets from being random.
            self.out_w_shared = nn.Parameter(torch.zeros(2 * hidden_dim))
            self.out_w_delta = nn.Parameter(torch.zeros(n_buckets, 2 * hidden_dim))
            self.out_b_shared = nn.Parameter(torch.zeros(()))
            self.out_b_delta = nn.Parameter(torch.zeros(n_buckets))
            nn.init.normal_(self.ft.weight, std=0.05)
            with torch.no_grad():
                self.ft.weight.data[768].zero_()
            nn.init.normal_(self.out_w_shared, std=0.02)

        def effective_out_w(self):
            return self.out_w_shared.unsqueeze(0) + self.out_w_delta

        def effective_out_b(self):
            return self.out_b_shared + self.out_b_delta

        def smooth_reg(self):
            if self.num_buckets <= 1:
                return self.out_w_delta.new_zeros(())
            return (self.out_w_delta[1:] - self.out_w_delta[:-1]).square().mean()

        def forward(self, w_feats32, b_feats32, stm, bucket):
            acc_w = self.ft(w_feats32) + self.ft_bias
            acc_b = self.ft(b_feats32) + self.ft_bias
            is_black = (stm > 0.5).unsqueeze(1)
            acc_stm = torch.where(is_black, acc_b, acc_w)
            acc_opp = torch.where(is_black, acc_w, acc_b)
            h = torch.clamp(torch.cat([acc_stm, acc_opp], dim=1), 0.0, 1.0).square()
            eff_w = self.effective_out_w()
            eff_b = self.effective_out_b()
            # Use Tensor Core matmul + gather instead of eff_w[bucket] to avoid CUDA atomicAdd
            # contention when num_buckets is small (e.g. 4 buckets for SixNet -> 5x faster).
            out_all = torch.matmul(h, eff_w.t()) + eff_b
            out_stm = out_all.gather(1, bucket.unsqueeze(1)).squeeze(1)
            # Return White-POV logit (1.0 == SCALE centipawns)
            return out_stm * (1.0 - 2.0 * stm)

    return TrapdoorNNUE(hidden_dim=hidden, n_buckets=num_buckets)


def run_selftest(data_paths):
    """Compare NumPy & PyTorch fixed-width unpackers against decode_sample() and sparse EmbeddingBag."""
    import torch
    import torch.nn as nn

    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    from run_datagen import decode_sample

    raw = load_raw_records(data_paths, target="all", max_samples=5000)
    batch = unpack_tdat_batch(raw, target="all")
    piece_map = "PNBRQKpnbrqk"

    devices = [torch.device("cpu")]
    if torch.cuda.is_available():
        devices.append(torch.device("cuda"))

    for i in range(raw.shape[0]):
        s = decode_sample(raw[i].tobytes())
        start = int(batch["offsets"][i])
        end = start + int(batch["counts"][i])
        wf = sorted(int(x) for x in batch["w_feats"][start:end])
        bf = sorted(int(x) for x in batch["b_feats"][start:end])

        exp_w = []
        exp_b = []
        for sq, ch in enumerate(s["board"]):
            if ch == ".":
                continue
            nib = piece_map.index(ch)
            exp_w.append(nib * 64 + sq)
            exp_b.append(((nib + 6) % 12) * 64 + (sq ^ 56))
        exp_w.sort()
        exp_b.sort()

        assert wf == exp_w, f"Sample {i} w_feats mismatch: {wf} != {exp_w}"
        assert bf == exp_b, f"Sample {i} b_feats mismatch: {bf} != {exp_b}"
        assert int(batch["stm"][i]) == s["stm"], f"Sample {i} stm mismatch"
        assert int(batch["score_cp"][i]) == s["score"], f"Sample {i} score mismatch"
        assert int(batch["wdl"][i]) == s["wdl"], f"Sample {i} wdl mismatch"
        assert int(batch["bucket"][i]) == s["left"], f"Sample {i} bucket mismatch"

    for dev in devices:
        unpacker = TdatUnpacker(dev, target="all")
        raw_t = torch.from_numpy(raw).to(dev)
        wf32, bf32, cnt, stm, bkt, sc, wdl = unpacker.unpack(raw_t)
        wf32_c = wf32.cpu().numpy()
        bf32_c = bf32.cpu().numpy()
        cnt_c = cnt.cpu().numpy()
        stm_c = stm.cpu().numpy()
        bkt_c = bkt.cpu().numpy()
        sc_c = sc.cpu().numpy()
        wdl_c = wdl.cpu().numpy()

        for i in range(raw.shape[0]):
            start = int(batch["offsets"][i])
            c_np = int(batch["counts"][i])
            assert int(cnt_c[i]) == c_np, f"[{dev}] Sample {i} count mismatch"
            assert np.array_equal(wf32_c[i, :c_np], batch["w_feats"][start : start + c_np]), (
                f"[{dev}] Sample {i} w_feats32 mismatch"
            )
            assert np.all(wf32_c[i, c_np:] == 768), f"[{dev}] Sample {i} w_feats32 pad mismatch"
            assert np.array_equal(bf32_c[i, :c_np], batch["b_feats"][start : start + c_np]), (
                f"[{dev}] Sample {i} b_feats32 mismatch"
            )
            assert np.all(bf32_c[i, c_np:] == 768), f"[{dev}] Sample {i} b_feats32 pad mismatch"
            assert float(stm_c[i]) == float(batch["stm"][i]), f"[{dev}] Sample {i} stm mismatch"
            assert int(bkt_c[i]) == int(batch["bucket"][i]), f"[{dev}] Sample {i} bucket mismatch"
            assert float(sc_c[i]) == float(batch["score_cp"][i]), f"[{dev}] Sample {i} score mismatch"
            assert float(wdl_c[i]) == float(batch["wdl"][i]), f"[{dev}] Sample {i} wdl mismatch"

        # Verify padded EmbeddingBag(769, padding_idx=768) matches sparse EmbeddingBag(768)
        torch.manual_seed(0)
        model = _make_model(hidden=64, num_buckets=25).to(dev)
        model.eval()
        sparse_ft = nn.EmbeddingBag(768, 64, mode="sum").to(dev)
        with torch.no_grad():
            sparse_ft.weight.copy_(model.ft.weight[:768])
            out_pad = model(wf32, bf32, stm, bkt)

            wf_s = torch.from_numpy(batch["w_feats"]).to(dev)
            bf_s = torch.from_numpy(batch["b_feats"]).to(dev)
            off_s = torch.from_numpy(batch["offsets"]).to(dev)
            acc_w = sparse_ft(wf_s, off_s) + model.ft_bias
            acc_b = sparse_ft(bf_s, off_s) + model.ft_bias
            is_black = (stm > 0.5).unsqueeze(1)
            acc_stm = torch.where(is_black, acc_b, acc_w)
            acc_opp = torch.where(is_black, acc_w, acc_b)
            h = torch.clamp(torch.cat([acc_stm, acc_opp], dim=1), 0.0, 1.0).square()
            out_sparse = (
                (h * model.effective_out_w()[bkt]).sum(dim=1) + model.effective_out_b()[bkt]
            ) * (1.0 - 2.0 * stm)
            max_diff = float((out_pad - out_sparse).abs().max().item())
            assert max_diff < 1e-5, f"[{dev}] EmbeddingBag parity diff too large: {max_diff}"
            assert float(model.ft.weight[768].abs().max().item()) == 0.0, f"[{dev}] pad row non-zero!"
        print(f"SELFTEST [{dev}] OK: {raw.shape[0]:,} samples exact, EmbeddingBag max_diff={max_diff:.2e}")

    print(f"SELFTEST PASSED: {raw.shape[0]:,} samples match decode_sample() bit-for-bit.")


def export_quantized_bin(model, out_bin, target, num_buckets, qa=QA, qb=QB, scale=SCALE):
    import torch

    out_bin = Path(out_bin)
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    target_id = {"predrop": 0, "postdrop": 1, "all": 2}[target]

    with torch.no_grad():
        ft_w = torch.round(model.ft.weight[:768].detach().cpu() * qa).clamp(-32767, 32767).to(torch.int16).numpy()
        ft_b = torch.round(model.ft_bias.detach().cpu() * qa).clamp(-32767, 32767).to(torch.int16).numpy()
        out_w = torch.round(model.effective_out_w().detach().cpu() * qb).clamp(-32767, 32767).to(torch.int16).numpy()
        out_b = torch.round(model.effective_out_b().detach().cpu() * (qa * qa * qb)).clamp(-2147483647, 2147483647).to(torch.int32).numpy()

    with out_bin.open("wb") as fh:
        # 32-byte header: magic(8) + target_id, L1, num_buckets, qa, qb, scale (6 * uint32)
        fh.write(MAGIC)
        fh.write(struct.pack("<6I", target_id, ft_w.shape[1], num_buckets, qa, qb, scale))
        fh.write(ft_w.astype("<i2", copy=False).tobytes())
        fh.write(ft_b.astype("<i2", copy=False).tobytes())
        fh.write(out_w.astype("<i2", copy=False).tobytes())
        fh.write(out_b.astype("<i4", copy=False).tobytes())

    size_kb = out_bin.stat().st_size / 1024.0
    print(f"Exported quantized model to {out_bin} ({size_kb:.1f} KB)")
    return ft_w, ft_b, out_w, out_b


def check_quant_equivalence(
    model, raw_val, target, ft_w_q, ft_b_q, out_w_q, out_b_q, qb=QB, scale=SCALE, six_buckets=4
):
    import torch

    n_chk = min(2048, raw_val.shape[0])
    sample_raw = raw_val[:n_chk]
    batch = unpack_tdat_batch(sample_raw, target=target, six_buckets=six_buckets)
    device = next(model.parameters()).device
    unpacker = TdatUnpacker(device, target=target, six_buckets=six_buckets)

    with torch.no_grad():
        wf32, bf32, _, stm, bkt, _, _ = unpacker.unpack(torch.from_numpy(sample_raw).to(device))
        cp_float = (model(wf32, bf32, stm, bkt) * scale).cpu().numpy()

    # Exact int64 quantized forward pass
    ft_w_i64 = ft_w_q.astype(np.int64)
    ft_b_i64 = ft_b_q.astype(np.int64)
    out_w_i64 = out_w_q.astype(np.int64)
    out_b_i64 = out_b_q.astype(np.int64)

    cp_quant = np.empty(n_chk, dtype=np.float64)
    for i in range(n_chk):
        s = int(batch["offsets"][i])
        e = s + int(batch["counts"][i])
        aw = ft_b_i64 + ft_w_i64[batch["w_feats"][s:e]].sum(axis=0)
        ab = ft_b_i64 + ft_w_i64[batch["b_feats"][s:e]].sum(axis=0)
        if batch["stm"][i] < 0.5:
            acc = np.concatenate([aw, ab])
            sign = 1.0
        else:
            acc = np.concatenate([ab, aw])
            sign = -1.0
        act = np.clip(acc, 0, QA)
        sq = act * act
        b_idx = int(batch["bucket"][i])
        raw_sum = int((sq * out_w_i64[b_idx]).sum() + out_b_i64[b_idx])
        cp_quant[i] = sign * raw_sum * scale / (QA * QA * qb)

    mae = float(np.mean(np.abs(cp_float - cp_quant)))
    max_err = float(np.max(np.abs(cp_float - cp_quant)))
    print(f"Float32 vs Int16 Quantized check ({n_chk} pos): MAE={mae:.2f} cp, Max={max_err:.2f} cp | "
          f"max |out_w_q|={int(np.abs(out_w_q).max())} (<=127 enables the engine's fast path)")


def _iter_prefetched_batches(raw_np, order_np, bs, device):
    """Stream raw uint8 (B, 32) batches from CPU RAM to CUDA via pinned memory prefetch queue."""
    import torch

    q = queue.Queue(maxsize=4)
    sentinel = object()
    err_box = []

    def producer():
        try:
            n = order_np.shape[0]
            for off in range(0, n, bs):
                idx = order_np[off : off + bs]
                chunk = raw_np[idx]
                t_cpu = torch.from_numpy(chunk)
                if device.type == "cuda":
                    t_cpu = t_cpu.pin_memory()
                q.put(t_cpu)
        except Exception as exc:
            err_box.append(exc)
        finally:
            q.put(sentinel)

    th = threading.Thread(target=producer, daemon=True)
    th.start()
    while True:
        item = q.get()
        if item is sentinel:
            break
        if device.type == "cuda":
            yield item.to(device, non_blocking=True)
        else:
            yield item
    th.join()
    if err_box:
        raise err_box[0]


def train(args):
    import torch
    import torch.nn.functional as F

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() and not args.cpu else "cpu")
    if device.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
    print(f"Device: {device} | Loading data from {args.data} (target={args.target})...", flush=True)

    trn_raw, val_raw, n_files = load_split_records(
        args.data, target=args.target, val_frac=args.val_frac, max_samples=args.max_samples)
    n_trn, n_val = trn_raw.shape[0], val_raw.shape[0]
    print(f"Loaded {n_trn + n_val:,} samples from {n_files} shard(s): train={n_trn:,}, "
          f"val={n_val:,} (last {args.val_frac:.1%} of each shard = unseen games)", flush=True)

    if args.scale == "auto":
        scale, mse_fit, mse400 = fit_wdl_scale(trn_raw, seed=args.seed)
        print(f"Eval->WDL scale fit: {scale} (MSE {mse_fit:.4f}; old fixed 400 gave {mse400:.4f})", flush=True)
    else:
        scale = int(args.scale)
    qb = args.qb
    out_clip = 127.0 / qb
    rng = np.random.default_rng(args.seed)

    gpu_resident = False
    if device.type == "cuda" and args.gpu_resident != "off":
        free_vram, _ = torch.cuda.mem_get_info(device)
        needed_bytes = trn_raw.nbytes + val_raw.nbytes + 4 * n_trn
        if args.gpu_resident == "on" or needed_bytes < int(0.55 * free_vram):
            gpu_resident = True
            trn_raw_t = torch.from_numpy(trn_raw).to(device)
            val_raw_t = torch.from_numpy(val_raw).to(device)
            gb = (trn_raw.nbytes + val_raw.nbytes) / (1024 ** 3)
            print(f"Mode: GPU-resident ({gb:.2f} GB in VRAM)", flush=True)
        else:
            free_gb = free_vram / (1024 ** 3)
            need_gb = needed_bytes / (1024 ** 3)
            print(
                f"Mode: Streaming prefetch (need {need_gb:.2f} GB, free VRAM {free_gb:.2f} GB)",
                flush=True,
            )
    else:
        print(f"Mode: {'Streaming prefetch' if device.type == 'cuda' else 'CPU'}", flush=True)

    unpacker = TdatUnpacker(device, target=args.target, six_buckets=args.six_buckets)
    num_buckets = {"predrop": 24, "postdrop": args.six_buckets, "all": 25}[args.target]
    model = _make_model(hidden=args.hidden, num_buckets=num_buckets).to(device)
    use_fused = device.type == "cuda"
    try:
        opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay, fused=use_fused)
    except TypeError:
        opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(
        opt, T_max=max(1, args.epochs), eta_min=args.lr * 0.01
    )
    use_bf16 = device.type == "cuda" and not args.no_bf16 and torch.cuda.is_bf16_supported()
    hflip = not args.no_hflip
    smooth_w = args.smooth_reg
    print(f"Config: L1={args.hidden} buckets={num_buckets} bs={args.batch_size} lr={args.lr} "
          f"wd={args.weight_decay} wdl_w={args.wdl_weight} hflip={hflip} bf16={use_bf16}", flush=True)

    def clamp_weights():
        with torch.no_grad():
            model.ft.weight.clamp_(-1.98, 1.98)
            model.ft.weight[768].zero_()
            model.ft_bias.clamp_(-1.98, 1.98)
            eff = (model.out_w_shared.unsqueeze(0) + model.out_w_delta).clamp(-out_clip, out_clip)
            model.out_w_delta.copy_(eff - model.out_w_shared.unsqueeze(0))

    bs = args.batch_size
    wdl_w = args.wdl_weight
    inv_scale = 1.0 / float(scale)

    def eval_val():
        model.eval()
        loss_sum = torch.zeros((), dtype=torch.float64, device=device)
        with torch.no_grad():
            for off in range(0, n_val, bs):
                if gpu_resident:
                    chunk_u8 = val_raw_t[off : off + bs]
                else:
                    chunk_u8 = torch.from_numpy(val_raw[off : off + bs]).to(device, non_blocking=True)
                wf32, bf32, _, stm, bkt, sc, wdl = unpacker.unpack(chunk_u8)
                pred = torch.sigmoid(model(wf32, bf32, stm, bkt))
                tgt = wdl_w * (wdl * 0.5) + (1.0 - wdl_w) * torch.sigmoid(sc * inv_scale)
                loss_sum += F.mse_loss(pred, tgt, reduction="sum").to(torch.float64)
        return float(loss_sum.item()) / max(1, n_val)

    best_val = float("inf")
    t_start = time.monotonic()
    for epoch in range(1, args.epochs + 1):
        model.train()
        trn_loss_sum = torch.zeros((), dtype=torch.float64, device=device)
        t_ep = time.monotonic()

        if gpu_resident:
            order = torch.randperm(n_trn, device=device, dtype=torch.int32)
            for off in range(0, n_trn, bs):
                idx = order[off : off + bs].long()
                chunk_u8 = trn_raw_t[idx]
                wf32, bf32, _, stm, bkt, sc, wdl = unpacker.unpack(chunk_u8, hflip=hflip)

                opt.zero_grad(set_to_none=True)
                with torch.autocast(device_type="cuda", dtype=torch.bfloat16, enabled=use_bf16):
                    pred = torch.sigmoid(model(wf32, bf32, stm, bkt))
                    tgt = wdl_w * (wdl * 0.5) + (1.0 - wdl_w) * torch.sigmoid(sc * inv_scale)
                    mse = F.mse_loss(pred, tgt)
                    loss = mse + (smooth_w * model.smooth_reg() if smooth_w > 0 else 0.0)
                loss.backward()
                opt.step()
                clamp_weights()

                trn_loss_sum += mse.detach().to(torch.float64) * chunk_u8.shape[0]
        else:
            order_np = rng.permutation(n_trn)
            batch_iter = (
                _iter_prefetched_batches(trn_raw, order_np, bs, device)
                if device.type == "cuda"
                else (torch.from_numpy(trn_raw[order_np[off : off + bs]]) for off in range(0, n_trn, bs))
            )
            for chunk_u8 in batch_iter:
                wf32, bf32, _, stm, bkt, sc, wdl = unpacker.unpack(chunk_u8, hflip=hflip)

                opt.zero_grad(set_to_none=True)
                with torch.autocast(device_type="cuda", dtype=torch.bfloat16, enabled=use_bf16):
                    pred = torch.sigmoid(model(wf32, bf32, stm, bkt))
                    tgt = wdl_w * (wdl * 0.5) + (1.0 - wdl_w) * torch.sigmoid(sc * inv_scale)
                    mse = F.mse_loss(pred, tgt)
                    loss = mse + (smooth_w * model.smooth_reg() if smooth_w > 0 else 0.0)
                loss.backward()
                opt.step()
                clamp_weights()

                trn_loss_sum += mse.detach().to(torch.float64) * chunk_u8.shape[0]

        sched.step()
        trn_loss = float(trn_loss_sum.item()) / max(1, n_trn)
        val_loss = eval_val()
        ep_s = time.monotonic() - t_ep
        rate = n_trn / max(0.001, ep_s)
        mark = ""
        if val_loss < best_val:
            best_val = val_loss
            mark = " *best*"
            if args.checkpoint:
                torch.save(model.state_dict(), args.checkpoint)
        print(
            f"Epoch {epoch:3d}/{args.epochs} | trn={trn_loss:.5f} | val={val_loss:.5f} | "
            f"lr={sched.get_last_lr()[0]:.2e} | {rate:,.0f} pos/s ({ep_s:.1f}s){mark}",
            flush=True,
        )

    print(f"Training complete in {time.monotonic() - t_start:.1f}s. Best val MSE={best_val:.5f}")
    if args.checkpoint and Path(args.checkpoint).exists():
        model.load_state_dict(torch.load(args.checkpoint, map_location=device))
    if args.export_bin:
        q = export_quantized_bin(model, args.export_bin, args.target, num_buckets, qb=qb, scale=scale)
        check_quant_equivalence(
            model, val_raw, args.target, *q, qb=qb, scale=scale, six_buckets=args.six_buckets
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selftest", nargs="+", type=Path, help="Verify unpackers & EmbeddingBag parity")
    parser.add_argument("--data", nargs="+", type=Path, help="Path(s) to .tdat file(s) or directories (recursive)")
    parser.add_argument("--target", choices=("predrop", "postdrop", "all"), default="predrop")
    parser.add_argument("--hidden", type=int, default=256)
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--batch-size", type=int, default=16384)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--weight-decay", type=float, default=0.0)
    parser.add_argument("--smooth-reg", type=float, default=1e-3, help="Adjacent-bucket smoothness penalty")
    parser.add_argument("--six-buckets", type=int, default=4, help="Piece-count output buckets for postdrop (SixNet)")
    parser.add_argument("--no-hflip", action="store_true", help="Disable exact horizontal-mirror augmentation")
    parser.add_argument("--no-bf16", action="store_true", help="Disable CUDA bfloat16 autocast")
    parser.add_argument("--wdl-weight", type=float, default=0.5, help="Blend: w*WDL + (1-w)*sigmoid(score/400)")
    parser.add_argument("--max-samples", type=int, help="Optional cap on loaded positions")
    parser.add_argument("--val-frac", type=float, default=0.02, help="Tail of each shard held out as unseen games")
    parser.add_argument("--scale", default="auto", help="Eval->WDL sigmoid scale in cp, or 'auto' to fit it")
    parser.add_argument("--qb", type=int, default=QB, help="Output weight quantization (<=127/max|w| keeps the fast path)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument(
        "--gpu-resident",
        choices=("auto", "on", "off"),
        default="auto",
        help="Store raw uint8 dataset directly in GPU VRAM (auto if <55%% free VRAM)",
    )
    parser.add_argument("--checkpoint", type=Path, default=Path("best_trapdoor_nnue.pt"))
    parser.add_argument("--export-bin", type=Path, default=Path("trapdoor_before_nnue.bin"))
    args = parser.parse_args()

    if args.selftest:
        run_selftest(args.selftest)
        return
    if not args.data:
        parser.error("--data is required unless using --selftest")
    train(args)


if __name__ == "__main__":
    main()
