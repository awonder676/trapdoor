"""Vectorized PyTorch/Colab NNUE trainer for Trapdoor Chess (.tdat shards).

Architecture (ply-bucketed SCReLU, matches TrapdoorAcc perspective indexing):
  768 -> L1 (white & black shared EmbeddingBag) -> concat [stm, opp] (2*L1)
      -> SCReLU: clamp(x, 0, 1)^2 -> bucketed linear head (24 buckets for predrop, 1 for postdrop)

Quantized C++ inference formula (magic = "TDNN0001"):
  sum_q = sum_i( clamp(acc_q[i], 0, QA)^2 * out_w_q[b, i] ) + out_b_q[b]   (int64)
  cp_stm = sum_q * SCALE / (QA * QA * QB)

Examples:
  # Verify vectorized NumPy decoder matches scalar decode_sample() (no PyTorch required):
  python trapdoor/train_nnue.py --selftest shards

  # Train Gen 1 Moves 1-12 (Before) NNUE on Google Colab / GCP GPU:
  python trapdoor/train_nnue.py --data shards --target predrop --hidden 256 --epochs 30 \
      --batch-size 16384 --wdl-weight 0.5 --export-bin trapdoor_before_nnue.bin
"""
import argparse
from pathlib import Path
import struct
import sys
import time

import numpy as np

RECORD_SIZE = 32
QA = 255
QB = 64
SCALE = 400
MAGIC = b"TDNN0001"


def load_raw_records(data_path, target="predrop", max_samples=None):
    """Load/filter raw uint8 (N, 32) records from .tdat file(s) using NumPy."""
    p = Path(data_path)
    files = sorted(p.glob("*.tdat")) if p.is_dir() else [p]
    if not files:
        raise FileNotFoundError(f"No .tdat files found at {data_path}")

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
        raise ValueError(f"No samples matched target={target!r} in {data_path}")
    raw = np.concatenate(chunks, axis=0)
    if max_samples is not None and len(raw) > max_samples:
        raw = raw[:max_samples]
    return raw


def unpack_tdat_batch(raw, target="predrop"):
    """Vectorized NumPy decoder: (B, 32) uint8 -> EmbeddingBag inputs + targets.

    Returns dict with:
      w_feats (int64), b_feats (int64), offsets (int64),
      stm (float32 0/1), bucket (int64), score_cp (float32 White POV), wdl (float32 0/1/2),
      counts (int64)
    """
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


def run_selftest(data_path):
    """Compare vectorized unpack_tdat_batch() against scalar run_datagen.decode_sample()."""
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    from run_datagen import decode_sample

    raw = load_raw_records(data_path, target="all", max_samples=5000)
    batch = unpack_tdat_batch(raw, target="all")
    piece_map = "PNBRQKpnbrqk"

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

    print(f"SELFTEST PASSED: {raw.shape[0]:,} samples match decode_sample() bit-for-bit.")


def export_quantized_bin(model, out_bin, target, num_buckets, qa=QA, qb=QB, scale=SCALE):
    import torch

    out_bin = Path(out_bin)
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    target_id = {"predrop": 0, "postdrop": 1, "all": 2}[target]

    with torch.no_grad():
        ft_w = torch.round(model.ft.weight.detach().cpu() * qa).clamp(-32767, 32767).to(torch.int16).numpy()
        ft_b = torch.round(model.ft_bias.detach().cpu() * qa).clamp(-32767, 32767).to(torch.int16).numpy()
        out_w = torch.round(model.out_w.detach().cpu() * qb).clamp(-32767, 32767).to(torch.int16).numpy()
        out_b = torch.round(model.out_b.detach().cpu() * (qa * qa * qb)).clamp(-2147483647, 2147483647).to(torch.int32).numpy()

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


def check_quant_equivalence(model, raw_val, target, ft_w_q, ft_b_q, out_w_q, out_b_q):
    import torch

    n_chk = min(2048, raw_val.shape[0])
    batch = unpack_tdat_batch(raw_val[:n_chk], target=target)
    device = next(model.parameters()).device

    with torch.no_grad():
        wf = torch.from_numpy(batch["w_feats"]).to(device)
        bf = torch.from_numpy(batch["b_feats"]).to(device)
        off = torch.from_numpy(batch["offsets"]).to(device)
        stm = torch.from_numpy(batch["stm"]).to(device)
        bkt = torch.from_numpy(batch["bucket"]).to(device)
        cp_float = (model(wf, bf, off, stm, bkt) * SCALE).cpu().numpy()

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
        cp_quant[i] = sign * raw_sum * SCALE / (QA * QA * QB)

    mae = float(np.mean(np.abs(cp_float - cp_quant)))
    max_err = float(np.max(np.abs(cp_float - cp_quant)))
    print(f"Float32 vs Int16 Quantized check ({n_chk} pos): MAE={mae:.2f} cp, Max={max_err:.2f} cp")


def train(args):
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class TrapdoorNNUE(nn.Module):
        def __init__(self, hidden=256, num_buckets=24):
            super().__init__()
            self.hidden = hidden
            self.num_buckets = num_buckets
            self.ft = nn.EmbeddingBag(768, hidden, mode="sum")
            self.ft_bias = nn.Parameter(torch.zeros(hidden))
            self.out_w = nn.Parameter(torch.zeros(num_buckets, 2 * hidden))
            self.out_b = nn.Parameter(torch.zeros(num_buckets))
            nn.init.normal_(self.ft.weight, std=0.05)
            nn.init.normal_(self.out_w, std=0.02)

        def forward(self, w_feats, b_feats, offsets, stm, bucket):
            acc_w = self.ft(w_feats, offsets) + self.ft_bias
            acc_b = self.ft(b_feats, offsets) + self.ft_bias
            is_black = (stm > 0.5).unsqueeze(1)
            acc_stm = torch.where(is_black, acc_b, acc_w)
            acc_opp = torch.where(is_black, acc_w, acc_b)
            h = torch.clamp(torch.cat([acc_stm, acc_opp], dim=1), 0.0, 1.0).square()
            w = self.out_w[bucket]
            b = self.out_b[bucket]
            out_stm = (h * w).sum(dim=1) + b
            # Return White-POV logit (1.0 == SCALE centipawns)
            return out_stm * (1.0 - 2.0 * stm)

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() and not args.cpu else "cpu")
    print(f"Device: {device} | Loading data from {args.data} (target={args.target})...", flush=True)

    raw = load_raw_records(args.data, target=args.target, max_samples=args.max_samples)
    rng = np.random.default_rng(args.seed)
    perm = rng.permutation(raw.shape[0])
    n_val = max(1, min(int(0.02 * raw.shape[0]), 200000))
    val_raw = raw[perm[:n_val]]
    trn_raw = raw[perm[n_val:]]
    print(f"Loaded {raw.shape[0]:,} samples: train={trn_raw.shape[0]:,}, val={val_raw.shape[0]:,}", flush=True)

    num_buckets = {"predrop": 24, "postdrop": 1, "all": 25}[args.target]
    model = TrapdoorNNUE(hidden=args.hidden, num_buckets=num_buckets).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, args.epochs), eta_min=args.lr * 0.01)

    bs = args.batch_size
    wdl_w = args.wdl_weight

    def eval_val():
        model.eval()
        loss_sum = 0.0
        n_seen = 0
        with torch.no_grad():
            for off in range(0, val_raw.shape[0], bs):
                chunk = val_raw[off : off + bs]
                b = unpack_tdat_batch(chunk, target=args.target)
                wf = torch.from_numpy(b["w_feats"]).to(device)
                bf = torch.from_numpy(b["b_feats"]).to(device)
                ofs = torch.from_numpy(b["offsets"]).to(device)
                stm = torch.from_numpy(b["stm"]).to(device)
                bkt = torch.from_numpy(b["bucket"]).to(device)
                sc = torch.from_numpy(b["score_cp"]).to(device)
                wdl = torch.from_numpy(b["wdl"]).to(device)

                pred = torch.sigmoid(model(wf, bf, ofs, stm, bkt))
                tgt = wdl_w * (wdl * 0.5) + (1.0 - wdl_w) * torch.sigmoid(sc / float(SCALE))
                loss = F.mse_loss(pred, tgt, reduction="sum")
                loss_sum += float(loss.item())
                n_seen += chunk.shape[0]
        return loss_sum / max(1, n_seen)

    best_val = float("inf")
    t_start = time.monotonic()
    for epoch in range(1, args.epochs + 1):
        model.train()
        order = rng.permutation(trn_raw.shape[0])
        trn_loss_sum = 0.0
        n_seen = 0
        t_ep = time.monotonic()

        for off in range(0, trn_raw.shape[0], bs):
            idx = order[off : off + bs]
            chunk = trn_raw[idx]
            b = unpack_tdat_batch(chunk, target=args.target)
            wf = torch.from_numpy(b["w_feats"]).to(device, non_blocking=True)
            bf = torch.from_numpy(b["b_feats"]).to(device, non_blocking=True)
            ofs = torch.from_numpy(b["offsets"]).to(device, non_blocking=True)
            stm = torch.from_numpy(b["stm"]).to(device, non_blocking=True)
            bkt = torch.from_numpy(b["bucket"]).to(device, non_blocking=True)
            sc = torch.from_numpy(b["score_cp"]).to(device, non_blocking=True)
            wdl = torch.from_numpy(b["wdl"]).to(device, non_blocking=True)

            opt.zero_grad(set_to_none=True)
            pred = torch.sigmoid(model(wf, bf, ofs, stm, bkt))
            tgt = wdl_w * (wdl * 0.5) + (1.0 - wdl_w) * torch.sigmoid(sc / float(SCALE))
            loss = F.mse_loss(pred, tgt)
            loss.backward()
            opt.step()

            # Quantization-aware clamping so int16 weights stay safely inside range
            with torch.no_grad():
                model.ft.weight.clamp_(-1.98, 1.98)
                model.ft_bias.clamp_(-1.98, 1.98)
                model.out_w.clamp_(-8.0, 8.0)

            trn_loss_sum += float(loss.item()) * chunk.shape[0]
            n_seen += chunk.shape[0]

        sched.step()
        trn_loss = trn_loss_sum / max(1, n_seen)
        val_loss = eval_val()
        ep_s = time.monotonic() - t_ep
        rate = n_seen / max(0.001, ep_s)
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
        q = export_quantized_bin(model, args.export_bin, args.target, num_buckets)
        check_quant_equivalence(model, val_raw, args.target, *q)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selftest", type=Path, help="Verify NumPy decoder against run_datagen.decode_sample()")
    parser.add_argument("--data", type=Path, help="Path to .tdat file or directory of shards")
    parser.add_argument("--target", choices=("predrop", "postdrop", "all"), default="predrop")
    parser.add_argument("--hidden", type=int, default=256)
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--batch-size", type=int, default=16384)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--wdl-weight", type=float, default=0.5, help="Blend: w*WDL + (1-w)*sigmoid(score/400)")
    parser.add_argument("--max-samples", type=int, help="Optional cap on loaded positions")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--cpu", action="store_true")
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
