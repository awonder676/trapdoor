'use strict';
const $ = id => document.getElementById(id);
const icon = name => '<svg aria-hidden="true"><use href="#' + name + '"/></svg>';
const glyph = p => '<svg aria-hidden="true" class="piece ' + (p === p.toLowerCase() ? 'black' : 'white')
  + '" viewBox="0 0 80 80"><use href="/pieces.svg#' + p.toLowerCase() + '"/></svg>';
const names = {k:'king', q:'queen', r:'rook', b:'bishop', n:'knight', p:'pawn'};
const demo = 'd2d4 d7d5 b1c3 b8c6 c1f4 e7e5 f4e5 c8g4 g1f3 f8b4 e2e3 d8e7 f1b5 g8f6 d1d3 f6e4 e1e2 b4c3 b5c6 b7c6 h2h3 e8d7 h3g4 c3b4 d3b3 f7f6'.split(' ');
const files = 'abcdefgh';
const storage = 'trapdoor-study-v1';
let state, study=new Study(), selected, pieces={}, flipped=false, drag, paused=false;
let rdrag=null, shapes=[], varChoiceIdx=0;
let currentRequest, searchRequest, explorerRequest, best, lineCount=3, toastTimer, busy=false;
let lastSeconds='3', activeTab='moves', currentStudyName='';
const layoutKey='trapdoor-layout-v1', engineKey='trapdoor-engine-v1';
const readJSON=key=>{try {return JSON.parse(localStorage.getItem(key))||{};} catch {return {};}};
const writeJSON=(key,value)=>{try {localStorage.setItem(key,JSON.stringify(value));} catch {}};
let layout=readJSON(layoutKey), engineCfg=readJSON(engineKey), serverCfg=null;
const turn = () => state.fen.split(' ')[1];
const ply = fen => (Number(fen.split(' ')[5]) - 1) * 2 + (fen.split(' ')[1] === 'b');
const freeChoice = Study.free;
const pendingSquare = () => {
  const first=Object.keys(state.legal)[0];
  return freeChoice(first) ? first.slice(0,2) : null;
};
const cursor = () => state.moves.length;
const watching = () => $('mode').value === 'watch';
const studying = () => $('mode').value === 'study' || cursor() < study.line.length;
const engineTurn = () => !studying() && (watching() || $('mode').value !== turn());

function toast(text) {
  clearTimeout(toastTimer);
  $('toast').textContent = text;
  toastTimer = setTimeout(() => $('toast').textContent='', 2900);
}
async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast('Copied to clipboard'); }
  catch { window.prompt('Copy this text', text); }
}
function post(path, data, signal) {
  return fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data),signal})
    .then(r => {if (!r.ok) throw Error('Cannot reach the local engine'); return r;});
}

function saveStudy() {
  const saved={fen:state.start,root:study.root,moves:study.line.map(n=>n.move),index:cursor()};
  try { localStorage.setItem(storage,JSON.stringify(saved)); }
  catch { toast('Could not save this study. Copy the moves to keep it.'); }
}
async function loadGame(fen, moves, {index=moves.length, practice=false, action='replace',
                                    alternatives=[], root}={}) {
  currentRequest?.abort();
  const controller = currentRequest = new AbortController();
  busy=true;
  try {
    const read = async list => {
      const data = await (await post('/position',{fen,moves:list},controller.signal)).json();
      if (data.error) throw Error(data.error);
      return data;
    };
    const full = await read(moves);
    const next = index < full.moves.length ? await read(full.moves.slice(0,index)) : full;
    // Imports are transactional. A bad sideline must leave the old tree intact.
    const candidate = action==='replace' ? new Study(root) : study;
    if (controller.signal.aborted) return;
    if (action!=='navigate') {
      const path=candidate.add(full);
      for (const alt of alternatives) candidate.add(await read(alt));
      if (controller.signal.aborted) return;
      candidate.select(path);
    }
    searchRequest?.abort();
    study=candidate;
    state=next;
    if (practice) {
      $('mode').value='study';
      flipped=turn()==='b';
      paused=true;
    }
    const champion=state.champion;
    $('engineName').textContent=champion?'Champion · '+(champion.edition||champion.step):'Fairy-Stockfish';
    $('engineName').title=champion?'Fairy-Stockfish · Weights '+champion.step+' · '+champion.sha256:'';
    $('import').close();
    selected=null;
    best=null;
    shapes=[];
    varChoiceIdx=0;
    saveStudy();
    render();
    analyse();
    loadExplorer();
    return true;
  } catch (error) {
    if (controller.signal.aborted) return;
    if ($('import').open) $('issue').textContent=error.message;
    else toast(error.message);
    return false;
  } finally {
    if (!controller.signal.aborted) busy=false;
  }
}

function go(index) {
  if (!state || index<0 || index>study.line.length || index===cursor()) return;
  loadGame(state.start,study.line.slice(0,index).map(n=>n.move),{action:'navigate'});
}
function play(move) {
  if (!busy && state && state.legal[move] && state.result==='*')
    loadGame(state.start,[...state.moves,move],{action:'extend'});
}
function coordinates(name) {
  const x = files.indexOf(name[0]), y=8-Number(name[1]);
  return flipped ? [7-x,7-y] : [x,y];
}
function drawArrow(move) {
  const path=$('hint').firstElementChild;
  path.setAttribute('d','');
  if (!move || freeChoice(move) || selected || !studying()) return;
  const [x,y]=coordinates(move), [a,b]=coordinates(move.slice(2));
  const length=100*Math.hypot(a-x,b-y)-15;
  const angle=Math.atan2(b-y,a-x)*180/Math.PI;
  path.setAttribute('transform','translate('+(x*100+50)+' '+(y*100+50)+') rotate('+angle+')');
  path.setAttribute('d','M22 -8 H'+(length-31)+' v-13 l32 21 -32 21 v-13 H22 Z');
}
const SHAPE_COLORS={green:'#38c95e', red:'#e84a4f', yellow:'#f2b93b', blue:'#3b9eff'};
function shapeColor(e) {
  if (e.shiftKey) return 'red';
  if (e.altKey) return 'yellow';
  if (e.ctrlKey || e.metaKey) return 'blue';
  return 'green';
}
function renderShapes(preview=null) {
  const svg=$('drawings');
  if (!svg) return;
  const list=preview ? [...shapes, preview] : shapes;
  const parts=[];
  for (const sh of list) {
    const col=SHAPE_COLORS[sh.color] || SHAPE_COLORS.green;
    const op=sh.preview ? '0.55' : '0.82';
    const [x,y]=coordinates(sh.from);
    const cx=x*100+50, cy=y*100+50;
    if (sh.from===sh.to) {
      parts.push(`<circle cx="${cx}" cy="${cy}" r="43" fill="none" stroke="${col}" stroke-width="8" opacity="${op}"/>`);
    } else {
      const [a,b]=coordinates(sh.to);
      const length=100*Math.hypot(a-x,b-y)-14;
      const angle=Math.atan2(b-y,a-x)*180/Math.PI;
      parts.push(`<path transform="translate(${cx} ${cy}) rotate(${angle})" d="M20 -7.5 H${length-30} v-13.5 l34 21 -34 21 v-13.5 H20 Z" fill="${col}" opacity="${op}"/>`);
    }
  }
  svg.innerHTML=parts.join('');
}
function toggleShape(from, to, color) {
  const idx=shapes.findIndex(s=>s.from===from && s.to===to);
  if (idx>=0) {
    if (shapes[idx].color===color) shapes.splice(idx,1);
    else shapes[idx].color=color;
  } else {
    shapes.push({from, to, color});
  }
  renderShapes();
}
function markSelection() {
  const targets = selected ? Object.keys(state.legal).filter(m => m.startsWith(selected)).map(m=>m.slice(2,4)) : [];
  for (const cell of $('board').children) {
    const square=cell.dataset.square;
    cell.classList.toggle('selected',square===selected);
    cell.classList.toggle('target',targets.includes(square) && !pieces[square]);
    cell.classList.toggle('capture',targets.includes(square) && Boolean(pieces[square]));
  }
  drawArrow(best);
}
function drawBoard() {
  const order = [...files], ranks=[8,7,6,5,4,3,2,1];
  if (flipped) {order.reverse(); ranks.reverse();}
  $('files').innerHTML=order.map(f=>'<span>'+f+'</span>').join('');
  $('ranks').innerHTML=ranks.map(r=>'<span>'+r+'</span>').join('');
  $('meter').classList.toggle('flipped',flipped);
  $('board').classList.toggle('dropped',!state.left);
  const cells=[], last=state.moves.at(-1) || '';
  for (const rank of ranks) for (const file of order) {
    const sq=file+rank, p=pieces[sq], cell=document.createElement('button');
    const gone=p==='*', dark=(files.indexOf(file)+rank)%2===1;
    const rim=rank===1||rank===8||file==='a'||file==='h';
    const checked=state.check && p===(turn()==='w'?'K':'k');
    cell.className=['square',dark?'dark':'',gone?'gone':rim?'rim':'',last.includes(sq)?'last':'',checked?'check':''].join(' ');
    cell.dataset.square=sq;
    cell.disabled=gone;
    let description=sq;
    if (p && !gone) {
      cell.innerHTML=glyph(p);
      description+=' '+(p===p.toUpperCase()?'White ':'Black ')+names[p.toLowerCase()];
    }
    cell.setAttribute('aria-label',description);
    cells.push(cell);
  }
  $('board').replaceChildren(...cells);
  markSelection();
  renderShapes();
}
function choose(square) {
  if (!state || busy || engineTurn() || state.result!=='*') return;
  const from=pendingSquare() || selected;
  const choices = Object.keys(state.legal).filter(m=>m.startsWith(from+square));
  if (choices.length>1) {
    const options=$('promote').querySelector('div');
    options.replaceChildren();
    for (const move of choices) {
      const b=document.createElement('button'), piece=move.at(-1);
      b.innerHTML=glyph(turn()==='w'?piece.toUpperCase():piece);
      b.setAttribute('aria-label',names[piece]);
      b.onclick=()=>{$('promote').close(); play(move);};
      options.append(b);
    }
    $('promote').showModal();
  } else if (choices.length) play(choices[0]);
  else {
    selected=selected!==square && Object.keys(state.legal).some(m=>m.startsWith(square)) ? square : null;
    markSelection();
  }
}
$('board').addEventListener('click',e=>{
  if (e.detail===0 && e.target.dataset.square) choose(e.target.dataset.square);
});
$('board').addEventListener('contextmenu',e=>e.preventDefault());
$('board').addEventListener('pointerdown',e=>{
  if (!e.isPrimary || !state) return;
  const cell=e.target.closest('button');
  if (e.button===2) {
    if (!cell || !cell.dataset.square) return;
    e.preventDefault();
    rdrag={from:cell.dataset.square, to:cell.dataset.square, color:shapeColor(e), id:e.pointerId};
    cell.setPointerCapture(e.pointerId);
    renderShapes({...rdrag, preview:true});
    return;
  }
  if (e.button!==0) return;
  if (shapes.length) {shapes=[]; renderShapes();}
  if (busy || engineTurn() || state.result!=='*') return;
  if (!cell || cell.disabled) return;
  drag={cell,sq:cell.dataset.square,x:e.clientX,y:e.clientY,id:e.pointerId};
  cell.setPointerCapture(e.pointerId);
});
$('board').addEventListener('pointermove',e=>{
  if (rdrag && rdrag.id===e.pointerId) {
    const target=document.elementFromPoint(e.clientX,e.clientY)?.closest('.square')?.dataset.square;
    if (target && target!==rdrag.to) {
      rdrag.to=target;
      renderShapes({...rdrag, preview:true});
    }
    return;
  }
  if (!drag || drag.id!==e.pointerId) return;
  if (!drag.ghost && Math.hypot(e.clientX-drag.x,e.clientY-drag.y)>6
      && Object.keys(state.legal).some(m=>m.startsWith(drag.sq))) {
    selected=drag.sq;
    markSelection();
    drag.ghost=drag.cell.firstElementChild.cloneNode(true);
    drag.cell.classList.add('dragging');
    drag.ghost.id='ghost';
    drag.ghost.style.width=drag.ghost.style.height=drag.cell.clientWidth+'px';
    document.body.append(drag.ghost);
  }
  if (drag.ghost) Object.assign(drag.ghost.style,{left:e.clientX+'px',top:e.clientY+'px'});
});
function stopDrag() {
  drag?.ghost?.remove();
  drag?.cell.classList.remove('dragging');
  drag=null;
  if (rdrag) {rdrag=null; renderShapes();}
}
$('board').addEventListener('pointercancel',stopDrag);
$('board').addEventListener('pointerup',e=>{
  if (rdrag && rdrag.id===e.pointerId) {
    const target=document.elementFromPoint(e.clientX,e.clientY)?.closest('.square')?.dataset.square || rdrag.to;
    const {from, color}=rdrag;
    rdrag=null;
    if (target) toggleShape(from, target, color);
    else renderShapes();
    return;
  }
  if (!drag || drag.id!==e.pointerId) return;
  const target=document.elementFromPoint(e.clientX,e.clientY)?.closest('.square')?.dataset.square;
  const sq=drag.ghost?target:drag.sq;
  stopDrag();
  if (sq) choose(sq);
});
function activeNode() {
  return cursor() ? study.line[cursor()-1] : null;
}
function currentChildren() {
  const node=activeNode() || study.root;
  return node?.children || [];
}
function renderVarChooser() {
  const box=$('varChooser');
  if (!box) return;
  const kids=currentChildren();
  if (kids.length < 2) {
    box.hidden=true;
    box.replaceChildren();
    varChoiceIdx=0;
    return;
  }
  if (varChoiceIdx >= kids.length) varChoiceIdx=0;
  box.hidden=false;
  box.replaceChildren();
  const hdr=document.createElement('div');
  hdr.className='var-chooser-hdr';
  hdr.innerHTML='<span>Variations</span><span>↑↓ · →</span>';
  box.append(hdr);
  const p=state ? ply(state.fen) : 0;
  const prefix=Math.floor(p/2)+1+(p%2?'...':'.');
  kids.forEach((child, idx)=>{
    const b=document.createElement('button');
    b.type='button';
    b.setAttribute('role','option');
    b.setAttribute('aria-selected',String(idx===varChoiceIdx));
    if (idx===varChoiceIdx) b.className='sel';
    const label=(freeChoice(child.move)?'':prefix)+child.san+(child.nag||'');
    b.innerHTML='<span>'+(idx===varChoiceIdx?'▸ ':'')+label+'</span>'+(idx===0?'<span class="var-tag">Main</span>':'');
    b.onclick=()=>stepIntoChild(idx);
    b.onpointerenter=()=>{
      varChoiceIdx=idx;
      box.querySelectorAll('button').forEach((el,i)=>{
        el.classList.toggle('sel',i===idx);
        const s=el.firstElementChild;
        if (s) s.textContent=(i===idx?'▸ ':'')+s.textContent.replace(/^▸ /,'');
      });
      drawArrow(child.move);
    };
    b.onpointerleave=()=>drawArrow(best);
    box.append(b);
  });
}
function stepIntoChild(idx) {
  const kids=currentChildren();
  const child=kids[idx];
  if (!child || !state) return;
  loadGame(state.start, [...state.moves, child.move], {action:'extend'});
}
function stepForward() {
  const kids=currentChildren();
  if (kids.length >= 2) {
    stepIntoChild(varChoiceIdx < kids.length ? varChoiceIdx : 0);
  } else {
    go(cursor()+1);
  }
}
function syncAnnoBar() {
  const node=activeNode();
  const has=Boolean(node);
  $('commentInput').disabled=!has;
  $('commentSave').disabled=!has;
  $('commentInput').value=node?.comment || '';
  document.querySelectorAll('#annoBar [data-nag]').forEach(b=>{
    b.disabled=!has;
    b.classList.toggle('on',Boolean(node && node.nag===b.dataset.nag));
  });
}
function drawHistory() {
  const list=$('history');
  const active=activeNode();
  list.replaceChildren();
  if (!study.line.length) {
    list.innerHTML=watching()
      ? '<div class="empty">Moves will appear here as the engine plays.</div>'
      : '<div class="empty">Select a piece or drag it to make a move.</div>';
  } else {
    const rootDiv=document.createElement('div');
    rootDiv.className='main-flow';
    list.append(rootDiv);

    function appendMoveSpan(container, node, path, p, needNum) {
      if (needNum) {
        const num=document.createElement('span');
        num.className='mnum';
        num.textContent=Math.floor(p/2)+1+(p%2?'...':'.');
        container.append(num);
      }
      const btn=document.createElement('button');
      btn.type='button';
      btn.className='mv'+(active===node?' active':'');
      btn.textContent=node.san;
      if (node.nag) {
        const n=document.createElement('span');
        n.className='nag';
        n.textContent=node.nag;
        btn.append(n);
      }
      if (active===node) btn.setAttribute('aria-current','step');
      btn.onclick=()=>loadGame(state.start,path,{action:'extend'});
      btn.oncontextmenu=e=>{
        e.preventDefault();
        openMoveMenu(e.clientX, e.clientY, path);
      };
      container.append(btn, ' ');
      if (node.comment) {
        const cm=document.createElement('span');
        cm.className='comment';
        cm.textContent=node.comment;
        cm.title='Click to edit comment';
        cm.onclick=()=>{
          loadGame(state.start,path,{action:'extend'}).then(()=>$('commentInput').focus());
        };
        container.append(cm, ' ');
      }
    }

    function drawLine(container, first, alternatives, prefix, p, depth) {
      let needNum=true;
      for (let node=first; node; node=node.children[0]) {
        const path=[...prefix,node.move];
        const isFree=freeChoice(node.move);
        appendMoveSpan(container, node, path, p, needNum && !isFree);
        if (!isFree && p===23) {
          const ev=document.createElement('span');
          ev.className='drop-inline';
          ev.textContent='↓ Rim dropped';
          container.append(ev, ' ');
        }
        if (alternatives.length) {
          for (const alt of alternatives) {
            const branch=document.createElement('div');
            branch.className='var-block';
            branch.setAttribute('role','group');
            branch.setAttribute('aria-label','Variation');
            const open=document.createElement('span');
            open.className='var-brace';
            open.textContent=depth===0?'[ ':'( ';
            branch.append(open);
            drawLine(branch, alt, [], prefix, p, depth+1);
            const close=document.createElement('span');
            close.className='var-brace';
            close.textContent=depth===0?']':')';
            branch.append(close);
            container.append(branch);
          }
        }
        if (!isFree) ++p;
        needNum=alternatives.length>0 || Boolean(node.comment) || (!isFree && p%2===0);
        prefix=path;
        alternatives=node.children.slice(1);
      }
    }
    drawLine(rootDiv,study.root.children[0],study.root.children.slice(1),[],state.start?ply(state.start):0,0);
  }
  const current=list.querySelector('.active');
  if (current) current.scrollIntoView({block:'nearest'});
  $('first').disabled=$('prev').disabled=!cursor();
  $('last').disabled=$('nextMove').disabled=cursor()===study.line.length;
  $('copyMoves').disabled=!study.line.length;
  const inVar=study.isVariation(cursor());
  $('promoteVar').disabled=!inVar;
  $('makeMain').disabled=!inVar;
  $('deleteLine').disabled=!cursor();
  syncAnnoBar();
  renderVarChooser();
}
function render() {
  stopDrag();
  pieces={};
  state.fen.split(' ')[0].split('/').forEach((line,y)=>{
    let x=0;
    for (const p of line) {
      if (Number(p)) x+=Number(p);
      else pieces[files[x++]+(8-y)]=p;
    }
  });
  const done=state.result!=='*';
  $('turn').className=done?'done':turn()==='b'?'black':'';
  $('turn').textContent=done?({'1-0':'White wins','0-1':'Black wins','1/2-1/2':'Draw'})[state.result]
    :(turn()==='w'?'White':'Black')+' to move'+(state.check?' · Check':'');
  const left=state.left;
  document.querySelector('.timer').classList.toggle('after',!left);
  $('deadline').textContent=left?'Rim drop':'Rim dropped';
  $('count').textContent=left?left+(left===1?' ply left':' plies left'):'6 × 6';
  $('explain').textContent=left?'After Black’s 12th move'
    :pendingSquare() && engineTurn()?'Free promotion on '+pendingSquare()
    :pendingSquare()?'Select '+pendingSquare()+' to promote for free':'Play continues on b2–g7';
  $('track').innerHTML=Array.from({length:12},(_,i)=>'<div>'+[0,1].map(j=>'<i class="'+(2*i+j<24-left?'spent':'')+'"></i>').join('')+'</div>').join('');
  $('track').hidden=!left;
  $('demo').hidden=!left || $('mode').value!=='study';
  $('meter').firstElementChild.style.height=done?(state.result==='1-0'?100:state.result==='0-1'?0:50)+'%':'50%';
  drawBoard();
  drawHistory();
}

function activity(text,running=false) {
  $('activity').title=text;
  $('activity').classList.toggle('running',running);
}
function formatSpeed(nps) {
  if (!nps) return '— kN/s';
  return nps >= 10000000 ? (nps/1000000).toFixed(1)+' Mn/s' : Math.round(nps/1000)+' kN/s';
}
function formatPvWithNumbers(sanMoves, uciMoves, startPly) {
  const parts=[];
  let p=startPly, needNum=true;
  for (let i=0; i<sanMoves.length; i++) {
    const isFree=freeChoice(uciMoves[i]);
    if (needNum && !isFree) parts.push(Math.floor(p/2)+1+(p%2?'...':'.')+sanMoves[i]);
    else parts.push(sanMoves[i]);
    if (!isFree) ++p;
    needNum=!isFree && p%2===0;
  }
  return parts;
}
function showAnalysis(data) {
  if (!data.lines.length) return;
  const first=data.lines[0];
  best=data.best || first.moves[0];
  $('depth').textContent='Depth='+data.depth+(data.seldepth?'/'+data.seldepth:'');
  $('speed').textContent=formatSpeed(data.nps);
  if (data.hashfull) {
    $('hashStat').hidden=false;
    $('hashStat').textContent='Hash '+(data.hashfull/10).toFixed(0)+'%';
  }
  activity(data.best?'Complete':'Analysing',!data.best);
  const fmtScore=row=>(row.value>0?'+':row.value<0?'−':'')+(row.kind==='mate'?'M'+Math.abs(row.value):(Math.abs(row.value)/100).toFixed(2));
  const topS=fmtScore(first);
  $('topScore').textContent=Math.abs(first.value)<=25 && first.kind!=='mate'?'= '+topS:topS;
  $('topScore').className='kib-box score-box'+(first.value>=0?' plus':'');
  const v=first.kind==='mate'?Math.sign(first.value)*2000:first.value;
  $('meter').firstElementChild.style.height=(50+48*Math.tanh(v/530))+'%';
  const basePly=ply(state.fen);
  $('lines').replaceChildren();
  data.lines.forEach((row, idx)=>{
    if (!row.san.length) return;
    const b=document.createElement('button');
    const score=fmtScore(row);
    const pvParts=formatPvWithNumbers(row.san, row.moves, basePly);
    b.className='pv-row';
    b.title=pvParts.join(' ');
    const scCls=row.value>20?'plus':row.value<-20?'neg':'';
    b.innerHTML='<span class="pv-rank">'+(idx+1)+'.</span><span class="pv-score '+scCls+'">('+score+'):</span><span class="pv-first">'+pvParts[0]+'</span> '+pvParts.slice(1).join(' ');
    b.onpointerenter=()=>drawArrow(row.moves[0]);
    b.onpointerleave=()=>drawArrow(best);
    b.onclick=()=>play(row.moves[0]);
    $('lines').append(b);
  });
  $('best').disabled=false;
  $('best').textContent='Play '+state.legal[best];
  drawArrow(best);
}
function notice(text, action, disabled=true) {
  $('lines').replaceChildren();
  const note=document.createElement('p');
  note.className='empty';
  note.textContent=text;
  $('lines').append(note);
  $('best').disabled=disabled;
  $('best').textContent=action;
}
function setToggle(stop) {
  $('toggle').innerHTML=icon(stop?'pause':'play');
  $('toggle').title=stop?'Pause search':'Start search';
  $('toggle').setAttribute('aria-label',$('toggle').title);
}
function syncTime() {
  const time=$('seconds');
  const analysis=$('mode').value==='study';
  if (!analysis && time.value==='infinite') time.value=lastSeconds;
  $('infinite').disabled=!analysis;
  if (time.value!=='infinite') lastSeconds=time.value;
}
async function analyse() {
  syncTime();
  if (!state) return;
  searchRequest?.abort();
  const controller=searchRequest=new AbortController();
  best=null;
  drawArrow(null);
  const done=state.result!=='*';
  const auto=engineTurn();
  $('toggle').disabled=done || (!studying()&&!auto);
  $('linesMinus').disabled=!studying() || lineCount<=1;
  $('linesPlus').disabled=!studying() || lineCount>=5;
  $('multipv').textContent=String(studying()?lineCount:1);
  $('depth').textContent='Depth=—';
  $('speed').textContent='— kN/s';
  $('hashStat').hidden=true;
  setToggle(false);
  if (done) {
    activity('Game over');
    const reason={capture:'King captured',material:'Insufficient material',drop:state.result==='1/2-1/2'?'Both kings fell':'King fell through the rim',
      fifty:'Fifty-move rule',repetition:'Threefold repetition',stalemate:'Stalemate',checkmate:'Checkmate'};
    notice(reason[state.reason]+' · '+state.result,'New game',false);
    return;
  }
  if (!studying()&&!auto) {
    activity('Your turn');
    notice('Make your move on the board.','Show analysis',false);
    return;
  }
  if (paused) {
    activity('Paused');
    notice('Start the search when you’re ready.','Start search',false);
    return;
  }
  setToggle(true);
  activity(auto?'Thinking':'Analysing',true);
  const player=turn()==='w'?'White':'Black';
  notice(auto?$('engineName').textContent+' is choosing a move.':'Evaluating position…',
    auto?(watching()?player+' to move':'Engine to move'):'Searching…');
  try {
    const seconds=$('seconds').value;
    const request={fen:state.start,moves:state.moves,mode:$('mode').value,
      seconds:seconds==='infinite'?seconds:Number(seconds),lines:auto?1:lineCount};
    if (serverCfg) Object.assign(request,{threads:engineThreads(),hash:engineHash()});
    const response=await post('/analyse',request,controller.signal);
    const stream=response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer='';
    while (true) {
      const {done,value}=await stream.read();
      if (done || controller.signal.aborted) break;
      buffer+=value;
      const rows=buffer.split('\n');
      buffer=rows.pop();
      for (const row of rows) {
        const data=JSON.parse(row);
        if (data.error) throw Error(data.error);
        if (!auto) showAnalysis(data);
        else $('depth').textContent='Depth '+data.depth;
        if (data.best) {
          setToggle(false);
          if (auto) play(data.best);
          return;
        }
      }
    }
    if (!controller.signal.aborted) throw Error('Search interrupted');
  } catch (error) {
    if (controller.signal.aborted) return;
    activity('Stopped');
    setToggle(false);
    best=null;
    notice(error.message,'Retry',false);
  }
}
function modeChange() {
  flipped=$('mode').value==='b';
  selected=null;
  paused=false;
  if (state) render();
  analyse();
}
$('mode').onchange=modeChange;
$('seconds').onchange=()=>{paused=false;analyse();};
$('linesMinus').onclick=()=>{if (lineCount>1) {lineCount--; paused=false; analyse();}};
$('linesPlus').onclick=()=>{if (lineCount<5) {lineCount++; paused=false; analyse();}};
document.querySelectorAll('#annoBar [data-nag]').forEach(b=>b.onclick=()=>{
  const node=activeNode();
  if (!node) return;
  node.nag = node.nag===b.dataset.nag ? '' : b.dataset.nag;
  saveStudy();
  drawHistory();
});
$('commentForm').onsubmit=e=>{
  e.preventDefault();
  const node=activeNode();
  if (!node) return;
  node.comment=$('commentInput').value.trim();
  saveStudy();
  drawHistory();
  $('commentInput').blur();
};
$('toggle').onclick=()=>{
  if ($('activity').classList.contains('running')) {
    paused=true;
    searchRequest?.abort();
    setToggle(false);
    activity('Paused');
    if (!best) notice('The search is paused.','Resume search',false);
  } else {paused=false; analyse();}
};
$('best').onclick=()=>{
  if (state.result!=='*') $('new').click();
  else if (best) play(best);
  else if (!studying()&&!engineTurn()) {$('mode').value='study';modeChange();}
  else {paused=false;analyse();}
};
$('new').onclick=()=>{paused=false; currentStudyName=''; loadGame('',[]);};
$('demo').onclick=()=>{paused=false;loadGame('',demo,{index:22});};
async function loadExplorer() {
  explorerRequest?.abort();
  const el = $('explorer');
  if (!state || !el) return;
  const controller = explorerRequest = new AbortController();
  try {
    const res = await post('/explorer', {fen: state.start, moves: state.moves}, controller.signal);
    const data = await res.json();
    if (controller.signal.aborted) return;
    $('dbCount').textContent = data.total ? String(data.total) : '';
    renderExplorer(data);
  } catch (err) {
    if (controller.signal.aborted) return;
    $('dbCount').textContent = '';
    el.innerHTML = '<div class="empty">Opening database unavailable.</div>';
  }
}
function renderExplorer(data) {
  const el = $('explorer');
  el.replaceChildren();
  if (!data || !data.db_games) {
    el.innerHTML = '<div class="empty">No game database loaded. Run game_db.py import to populate results/trapdoor_games.db.</div>';
    return;
  }
  if (!data.total) {
    el.innerHTML = '<div class="empty">No games in the database (' + data.db_games + ' total) reached this position.</div>';
    return;
  }
  const wp = (data.w * 100 / data.total).toFixed(0);
  const dp = (data.d * 100 / data.total).toFixed(0);
  const lp = (data.l * 100 / data.total).toFixed(0);
  const summary = document.createElement('div');
  summary.className = 'db-summary';
  const leftSpan = document.createElement('span');
  leftSpan.textContent = data.total + ' game' + (data.total === 1 ? '' : 's') + ' · W ' + wp + '% · D ' + dp + '% · L ' + lp + '%';
  summary.append(leftSpan);
  if (data.transpositions > 1) {
    const badge = document.createElement('span');
    badge.className = 'db-badge';
    badge.title = data.transpositions + ' distinct move orders reached this exact position';
    badge.textContent = data.transpositions + ' move orders';
    summary.append(badge);
  }
  el.append(summary);

  for (const m of data.moves) {
    const row = document.createElement('button');
    row.className = 'db-move';
    row.type = 'button';
    const san = document.createElement('span');
    san.className = 'db-san';
    san.textContent = m.san;
    const cnt = document.createElement('span');
    cnt.className = 'db-cnt';
    cnt.textContent = String(m.total);
    const bar = document.createElement('div');
    bar.className = 'wdl-bar';
    bar.title = 'White ' + m.w + ' (' + m.w_pct + '%) · Draw ' + m.d + ' (' + m.d_pct + '%) · Black ' + m.l + ' (' + m.l_pct + '%)';
    for (const [cls, pct, lbl] of [['w', m.w_pct, m.w_pct >= 18 ? Math.round(m.w_pct) + '%' : ''],
                                   ['d', m.d_pct, m.d_pct >= 18 ? Math.round(m.d_pct) + '%' : ''],
                                   ['l', m.l_pct, m.l_pct >= 18 ? Math.round(m.l_pct) + '%' : '']]) {
      if (pct <= 0) continue;
      const seg = document.createElement('span');
      seg.className = cls;
      seg.style.width = pct + '%';
      seg.textContent = lbl;
      bar.append(seg);
    }
    const ev = document.createElement('span');
    ev.className = 'db-eval';
    ev.textContent = m.avg_eval === null || m.avg_eval === undefined ? '' : (m.avg_eval > 0 ? '+' : '') + m.avg_eval.toFixed(2);
    row.append(san, cnt, bar, ev);
    row.onpointerenter = () => drawArrow(m.uci);
    row.onpointerleave = () => drawArrow(best);
    row.onclick = () => play(m.uci);
    el.append(row);
  }

  if (data.games && data.games.length) {
    const hdr = document.createElement('div');
    hdr.className = 'db-section';
    hdr.textContent = 'Games from this position';
    el.append(hdr);
    for (const g of data.games) {
      const btn = document.createElement('button');
      btn.className = 'db-game';
      btn.type = 'button';
      const title = document.createElement('span');
      title.className = 'db-game-title';
      title.textContent = g.white + ' vs ' + g.black;
      const res = document.createElement('span');
      res.className = 'db-game-res';
      res.textContent = g.result === '1/2-1/2' ? '½–½' : g.result;
      const meta = document.createElement('span');
      meta.className = 'db-game-meta';
      const nextMv = g.move_uci ? 'played ' + g.move_uci + ' · ' : '';
      meta.textContent = nextMv + (g.tc || '') + (g.reason ? ' · ' + g.reason : '') + ' · ' + g.plies + ' plies';
      btn.append(title, res, meta);
      btn.onclick = () => {
        const list = g.moves.split(' ').filter(Boolean);
        let targetIdx = 0, p = 0;
        for (let i = 0; i < list.length && p < g.ply; i++) {
          targetIdx = i + 1;
          if (!freeChoice(list[i])) p++;
        }
        setTab('moves');
        loadGame('', list, {index: targetIdx});
      };
      el.append(btn);
    }
  }
}
function setTab(tab) {
  activeTab = tab;
  const isMoves = tab === 'moves';
  const isStudies = tab === 'studies';
  const isDb = tab === 'db';
  $('tabMoves').classList.toggle('active', isMoves);
  $('tabMoves').setAttribute('aria-selected', String(isMoves));
  $('tabStudies').classList.toggle('active', isStudies);
  $('tabStudies').setAttribute('aria-selected', String(isStudies));
  $('tabDb').classList.toggle('active', isDb);
  $('tabDb').setAttribute('aria-selected', String(isDb));
  $('history').hidden = !isMoves;
  $('moveTools').hidden = !isMoves;
  $('annoBar').hidden = !isMoves;
  $('studiesPane').hidden = !isStudies;
  $('explorer').hidden = !isDb;
}
$('tabMoves').onclick = () => setTab('moves');
$('tabStudies').onclick = () => { setTab('studies'); loadStudies(); };
$('tabDb').onclick = () => { setTab('db'); loadExplorer(); };

// Direct local-PC folder storage via File System Access API (persisted in IndexedDB).
// Lets saves land directly in your Windows "My Studies" folder even when analyzing on a remote Vast.ai box.
let localDirHandle = null;
function openHandleDB() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open('trapdoor-fs-v1', 1);
    req.onupgradeneeded = () => req.result.createObjectStore('handles');
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
async function loadStoredDirHandle() {
  if (!window.showDirectoryPicker) return null;
  try {
    const db = await openHandleDB();
    return await new Promise((resolve, reject) => {
      const tx = db.transaction('handles', 'readonly');
      const req = tx.objectStore('handles').get('studiesDir');
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => reject(req.error);
    });
  } catch { return null; }
}
async function storeDirHandle(handle) {
  try {
    const db = await openHandleDB();
    await new Promise((resolve, reject) => {
      const tx = db.transaction('handles', 'readwrite');
      tx.objectStore('handles').put(handle, 'studiesDir');
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error);
    });
  } catch {}
}
async function ensureDirPermission(handle, write = true) {
  if (!handle) return false;
  const opts = {mode: write ? 'readwrite' : 'read'};
  if ((await handle.queryPermission(opts)) === 'granted') return true;
  return (await handle.requestPermission(opts)) === 'granted';
}
async function pickLocalFolder() {
  if (!window.showDirectoryPicker) {
    toast('Use Chrome or Edge to link a direct PC folder');
    return null;
  }
  try {
    const h = await window.showDirectoryPicker({id: 'trapdoor-studies', mode: 'readwrite'});
    localDirHandle = h;
    await storeDirHandle(h);
    updateSaveNote();
    toast('Linked PC folder: ' + h.name);
    await loadStudies();
    return h;
  } catch (err) {
    if (err?.name !== 'AbortError') toast('Could not link folder: ' + err.message);
    return null;
  }
}
function cleanFileName(name) {
  return name.replace(/[<>:"/\\|?*\x00-\x1f]+/g, '').trim().replace(/^[. ]+|[. ]+$/g, '').replace(/\s+/g, ' ').slice(0, 80);
}
async function writeLocalStudy(name, rec, pgnDoc) {
  if (!localDirHandle || !(await ensureDirPermission(localDirHandle, true))) return false;
  const sid = cleanFileName(name);
  if (!sid) throw Error('Enter a valid study name.');
  const pgnHandle = await localDirHandle.getFileHandle(sid + '.pgn', {create: true});
  const w1 = await pgnHandle.createWritable();
  await w1.write(pgnDoc);
  await w1.close();
  const metaDir = await localDirHandle.getDirectoryHandle('.meta', {create: true});
  const metaHandle = await metaDir.getFileHandle(sid + '.study.json', {create: true});
  const w2 = await metaHandle.createWritable();
  await w2.write(JSON.stringify(rec, null, 2));
  await w2.close();
  return true;
}
async function listLocalStudies() {
  if (!localDirHandle || !(await ensureDirPermission(localDirHandle, false))) return null;
  const out = [];
  try {
    const metaDir = await localDirHandle.getDirectoryHandle('.meta');
    for await (const [fname, handle] of metaDir.entries()) {
      if (handle.kind !== 'file' || !fname.endsWith('.study.json')) continue;
      try {
        const f = await handle.getFile();
        const meta = JSON.parse(await f.text());
        const sid = fname.slice(0, -'.study.json'.length);
        out.push({id: sid, name: meta.name || sid, pgn: meta.pgn || '', updated: meta.updated || Math.floor(f.lastModified / 1000), local: true});
      } catch {}
    }
  } catch {}
  out.sort((a, b) => (b.updated || 0) - (a.updated || 0));
  return out;
}
async function loadLocalStudy(sid) {
  if (!localDirHandle || !(await ensureDirPermission(localDirHandle, false))) return null;
  const metaDir = await localDirHandle.getDirectoryHandle('.meta');
  const h = await metaDir.getFileHandle(sid + '.study.json');
  return JSON.parse(await (await h.getFile()).text());
}
async function deleteLocalStudy(sid) {
  if (!localDirHandle || !(await ensureDirPermission(localDirHandle, true))) return false;
  try { await localDirHandle.removeEntry(sid + '.pgn'); } catch {}
  try {
    const metaDir = await localDirHandle.getDirectoryHandle('.meta');
    await metaDir.removeEntry(sid + '.study.json');
  } catch {}
  return true;
}

function updateSaveNote() {
  const note = $('saveDestNote');
  if (!note) return;
  note.textContent = localDirHandle
    ? 'Saving directly to your PC folder: ' + localDirHandle.name + ' (overwrites same filename)'
    : 'Tip: click "Link PC folder" to save directly into your Windows "My Studies" folder (even when using Vast.ai).';
}
function suggestStudyName() {
  if (currentStudyName) return currentStudyName;
  const firstMoves = study.line.slice(0, 4).map(n => n.san).join(' ');
  return firstMoves || 'Trapdoor Study';
}
function openSaveStudy() {
  $('studyNameInput').value = suggestStudyName();
  updateSaveNote();
  $('saveStudyDialog').showModal();
  $('studyNameInput').select();
}
async function performSave(name) {
  const clean = cleanFileName(name);
  if (!clean) { toast('Enter a valid study name'); return; }
  const pgn = study.notation(state.start ? ply(state.start) : 0, {pgn: true});
  const pgnDoc = study.pgnDocument(clean, state.start || '');
  const rec = {
    id: clean,
    name: clean,
    fen: state.start || '',
    root: study.root,
    moves: study.line.map(n => n.move),
    index: cursor(),
    pgn,
    updated: Math.floor(Date.now() / 1000),
  };
  let savedLocal = false;
  if (localDirHandle) {
    try { savedLocal = await writeLocalStudy(clean, rec, pgnDoc); } catch (err) { toast('PC save error: ' + err.message); }
  }
  let serverStudies = null;
  try {
    const res = await post('/studies/save', {...rec, pgn_doc: pgnDoc});
    const data = await res.json();
    if (!data.error) serverStudies = data.studies || [];
  } catch {}
  currentStudyName = clean;
  if ($('saveStudyDialog').open) $('saveStudyDialog').close();
  await loadStudies(serverStudies);
  toast((savedLocal ? 'Saved to PC (' + localDirHandle.name + '/' : 'Saved "') + clean + '.pgn"' + (savedLocal ? ')' : ''));
}
$('saveStudyBtn').onclick = () => {
  if (currentStudyName) performSave(currentStudyName);
  else openSaveStudy();
};
$('saveAsBtn').onclick = openSaveStudy;
$('pickLocalDirBtn').onclick = pickLocalFolder;
$('saveStudyForm').onsubmit = async e => {
  e.preventDefault();
  await performSave($('studyNameInput').value.trim());
};
async function loadStudies(fallbackList = null) {
  const localList = await listLocalStudies();
  if (localList !== null) {
    renderStudies(localList, true);
    return;
  }
  if (fallbackList !== null) {
    renderStudies(fallbackList, false);
    return;
  }
  try {
    const r = await fetch('/studies');
    if (!r.ok) return;
    const data = await r.json();
    renderStudies(data.studies || [], false);
  } catch {}
}
function downloadPgn(name, pgn) {
  const today = new Date().toISOString().slice(0, 10).replace(/-/g, '.');
  const text = `[Event "${name}"]\n[Site "Trapdoor Chess"]\n[Date "${today}"]\n[Round "?"]\n[White "?"]\n[Black "?"]\n[Result "*"]\n\n${pgn || '*'}${pgn ? ' *' : ''}\n`;
  const blob = new Blob([text], {type: 'application/x-chess-pgn'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = cleanFileName(name) + '.pgn';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
function renderStudies(list, isLocal = false) {
  $('studyCount').textContent = list.length ? String(list.length) : '';
  const el = $('studiesPane');
  el.replaceChildren();
  const top = document.createElement('div');
  top.className = 'studies-top';
  const info = document.createElement('span');
  info.textContent = isLocal
    ? list.length + ' in PC folder: ' + localDirHandle.name
    : list.length + ' saved stud' + (list.length === 1 ? 'y' : 'ies') + ' (server)';
  const btnWrap = document.createElement('div');
  btnWrap.style.display = 'flex';
  btnWrap.style.gap = '6px';
  if (window.showDirectoryPicker) {
    const linkBtn = document.createElement('button');
    linkBtn.type = 'button';
    linkBtn.style.border = '1px solid var(--line)';
    linkBtn.style.minHeight = '26px';
    linkBtn.style.padding = '2px 8px';
    linkBtn.style.fontSize = '12px';
    linkBtn.textContent = localDirHandle ? '📁 Change PC folder' : '📁 Link PC folder';
    linkBtn.onclick = pickLocalFolder;
    btnWrap.append(linkBtn);
  }
  const addBtn = document.createElement('button');
  addBtn.type = 'button';
  addBtn.className = 'primary';
  addBtn.style.minHeight = '26px';
  addBtn.style.padding = '3px 10px';
  addBtn.style.fontSize = '12px';
  addBtn.textContent = '+ Save as…';
  addBtn.onclick = openSaveStudy;
  btnWrap.append(addBtn);
  top.append(info, btnWrap);
  el.append(top);
  if (!list.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = 'No saved studies yet. Click "Link PC folder" (pick My Studies) then press Ctrl+S to save Lichess/ChessBase-compatible .pgn files directly on your PC.';
    el.append(empty);
    return;
  }
  for (const s of list) {
    const row = document.createElement('div');
    row.className = 'study-item';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'study-open';
    const title = document.createElement('span');
    title.className = 'study-title';
    title.textContent = s.name + '.pgn';
    const prev = document.createElement('span');
    prev.className = 'study-preview';
    prev.textContent = s.pgn || '(empty)';
    open.append(title, prev);
    open.onclick = async () => {
      try {
        const data = s.local ? await loadLocalStudy(s.id) : await (await post('/studies/load', {id: s.id})).json();
        if (!data || data.error) throw Error(data?.error || 'Could not load study');
        currentStudyName = data.name || s.name;
        setTab('moves');
        await loadGame(data.fen || '', data.moves || [], {index: data.index ?? (data.moves || []).length, root: data.root});
        toast('Loaded "' + currentStudyName + '.pgn"');
      } catch (err) { toast(err.message || 'Could not load study'); }
    };
    const acts = document.createElement('div');
    acts.className = 'study-actions';
    const dl = document.createElement('button');
    dl.type = 'button';
    dl.textContent = '.pgn';
    dl.title = 'Download standard PGN';
    dl.onclick = () => downloadPgn(s.name, s.pgn);
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'del';
    del.textContent = '✕';
    del.title = 'Delete study';
    del.onclick = async () => {
      try {
        if (s.local) await deleteLocalStudy(s.id);
        try { await post('/studies/delete', {id: s.id}); } catch {}
        if (currentStudyName === s.name) currentStudyName = '';
        await loadStudies();
        toast('Deleted "' + s.name + '.pgn"');
      } catch (err) { toast(err.message || 'Could not delete study'); }
    };
    acts.append(dl, del);
    row.append(open, acts);
    el.append(row);
  }
}

$('first').onclick=()=>go(0);
$('prev').onclick=()=>go(cursor()-1);
$('nextMove').onclick=()=>stepForward();
$('last').onclick=()=>go(study.line.length);
$('reverse').onclick=()=>{flipped=!flipped;drawBoard();};
$('fen').onclick=()=>copy(state.fen);
$('copyMoves').onclick=()=>copy(study.pgnDocument(currentStudyName || 'Trapdoor Study', state.start || ''));
$('promoteVar').onclick=()=>{
  if (!study.promoteOne(cursor())) return;
  saveStudy();
  drawHistory();
  toast('Variation promoted up one level');
};
$('makeMain').onclick=()=>{
  study.promote(cursor());
  saveStudy();
  drawHistory();
  toast('Variation promoted to the main line');
};
function deleteAfterCursor() {
  if (!study.deleteAfter(cursor())) {toast('No moves after current position'); return;}
  saveStudy();
  drawHistory();
  toast('Deleted moves after current move');
}
let ctxPath=null;
function closeMoveMenu() {
  $('ctxMenu').hidden=true;
  ctxPath=null;
}
async function openMoveMenu(x, y, path) {
  await loadGame(state.start, path, {action:'extend'});
  ctxPath=path;
  const menu=$('ctxMenu');
  const inVar=study.isVariation(cursor());
  const hasAfter=Boolean(activeNode()?.children?.length);
  menu.querySelector('[data-ctx="promoteOne"]').disabled=!inVar;
  menu.querySelector('[data-ctx="makeMain"]').disabled=!inVar;
  menu.querySelector('[data-ctx="deleteLine"]').disabled=!cursor();
  menu.querySelector('[data-ctx="deleteLine"]').textContent=inVar?'✕ Delete variation':'✕ Delete from here';
  menu.querySelector('[data-ctx="deleteAfter"]').disabled=!hasAfter;
  menu.hidden=false;
  const mw=menu.offsetWidth||220, mh=menu.offsetHeight||180;
  menu.style.left=Math.min(x, window.innerWidth-mw-8)+'px';
  menu.style.top=Math.min(y, window.innerHeight-mh-8)+'px';
}
$('ctxMenu').addEventListener('click',e=>{
  const btn=e.target.closest('button[data-ctx]');
  if (!btn || btn.disabled) return;
  const action=btn.dataset.ctx;
  closeMoveMenu();
  if (action==='promoteOne') $('promoteVar').click();
  else if (action==='makeMain') $('makeMain').click();
  else if (action==='deleteLine') $('deleteLine').click();
  else if (action==='deleteAfter') deleteAfterCursor();
  else if (action==='comment' && activeNode()) $('commentInput').focus();
});
document.addEventListener('pointerdown',e=>{
  if (!$('ctxMenu').hidden && !e.target.closest('#ctxMenu')) closeMoveMenu();
});
window.addEventListener('blur',closeMoveMenu);

$('deleteLine').onclick=()=>{
  const inVar=study.isVariation(cursor());
  const nextMoves=study.deleteLine(cursor());
  if (!nextMoves) return;
  saveStudy();
  loadGame(state.start,nextMoves,{action:'navigate'});
  toast(inVar?'Variation deleted':'Moves deleted from cursor');
};
$('rules').onclick=()=>$('help').showModal();
function positionSource() {
  $('issue').textContent='';
  $('practiceHint').hidden=!$('practice').value;
  $('customPosition').hidden=!!$('practice').value;
}
$('practice').onchange=positionSource;
$('load').onclick=()=>{positionSource();$('import').showModal();};
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
$('importForm').onsubmit=async e=>{
  e.preventDefault();
  if ($('practice').value) {
    const source=$('practice').value;
    const fen=source.startsWith('fen:')?source.slice(4):'';
    const moves=fen?[]:source.split(' ');
    if (await loadGame(fen,moves,{practice:true})) $('practice').value='';
    return;
  }
  try {
    const [moves,...alternatives]=Study.paths($('notation').value);
    const fen=$('start').value.trim();
    if (!fen&&!moves.length) throw Error('Enter a FEN or a line of moves.');
    if (await loadGame(fen,moves,{alternatives})) $('importForm').reset();
  } catch (error) { $('issue').textContent=error.message; }
};
document.addEventListener('keydown',e=>{
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='s') {
    e.preventDefault();
    if (state) {
      if (currentStudyName) performSave(currentStudyName);
      else openSaveStudy();
    }
    return;
  }
  if (!state || document.querySelector('dialog[open]') || e.target.tagName==='SELECT' || e.target.tagName==='INPUT'
      || e.target.tagName==='TEXTAREA' || e.metaKey || e.ctrlKey || e.altKey) return;
  const kids=currentChildren();
  if (kids.length >= 2 && (e.key==='ArrowUp' || e.key==='ArrowDown')) {
    e.preventDefault();
    varChoiceIdx=(varChoiceIdx + (e.key==='ArrowDown' ? 1 : -1) + kids.length) % kids.length;
    renderVarChooser();
    drawArrow(kids[varChoiceIdx].move);
    return;
  }
  if (kids.length >= 2 && e.key==='Enter') {
    e.preventDefault();
    stepForward();
    return;
  }
  const key={ArrowLeft:'prev',ArrowRight:'nextMove',Home:'first',End:'last',f:'reverse'}[e.key];
  if (key) {e.preventDefault();$(key).click();}
  if (e.key==='c' && activeNode()) {e.preventDefault(); $('commentInput').focus();}
  if (e.key===']') {e.preventDefault(); deleteAfterCursor();}
  if (e.key==='Escape') {closeMoveMenu(); selected=null; shapes=[]; renderShapes(); markSelection();}
});
// Layout: the board width is set by dragging the divider; the move list takes the rest.
const wide=()=>window.innerWidth>960;
function maxBoard() {
  return Math.max(280,Math.min(window.innerHeight-130,window.innerWidth-40-35-14-36-340));
}
function applyLayout() {
  const root=document.documentElement.style;
  if (layout.board && wide()) root.setProperty('--board',Math.round(Math.min(Math.max(layout.board,280),maxBoard()))+'px');
  else root.removeProperty('--board');
  if (layout.kib && wide()) root.setProperty('--kib',Math.round(Math.min(Math.max(layout.kib,130),520))+'px');
  else root.removeProperty('--kib');
  root.setProperty('--moves',(layout.font||14)+'px');
}
function resizeBoard(width) {
  layout.board=Math.min(Math.max(width,280),maxBoard());
  applyLayout();
}
$('split').addEventListener('pointerdown',e=>{
  if (e.button!==0) return;
  e.preventDefault();
  $('split').setPointerCapture(e.pointerId);
  $('split').classList.add('active');
  const left=$('board').getBoundingClientRect().left;
  const move=ev=>resizeBoard(ev.clientX-left-8);
  const up=()=>{
    $('split').classList.remove('active');
    $('split').removeEventListener('pointermove',move);
    writeJSON(layoutKey,layout);
  };
  $('split').addEventListener('pointermove',move);
  $('split').addEventListener('pointerup',up,{once:true});
  $('split').addEventListener('pointercancel',up,{once:true});
});
$('split').addEventListener('dblclick',()=>{delete layout.board; applyLayout(); writeJSON(layoutKey,layout);});
$('split').addEventListener('keydown',e=>{
  const step={ArrowLeft:-24,ArrowRight:24}[e.key];
  if (!step) return;
  e.preventDefault(); e.stopPropagation();
  resizeBoard($('board').getBoundingClientRect().width+step);
  writeJSON(layoutKey,layout);
});
$('hsplit').addEventListener('pointerdown',e=>{
  if (e.button!==0) return;
  e.preventDefault();
  $('hsplit').setPointerCapture(e.pointerId);
  $('hsplit').classList.add('active');
  const asideRect=document.querySelector('aside').getBoundingClientRect();
  const move=ev=>{
    layout.kib=Math.min(Math.max(asideRect.bottom-ev.clientY-6, 130), Math.max(240, asideRect.height-180));
    applyLayout();
  };
  const up=()=>{
    $('hsplit').classList.remove('active');
    $('hsplit').removeEventListener('pointermove',move);
    writeJSON(layoutKey,layout);
  };
  $('hsplit').addEventListener('pointermove',move);
  $('hsplit').addEventListener('pointerup',up,{once:true});
  $('hsplit').addEventListener('pointercancel',up,{once:true});
});
$('hsplit').addEventListener('dblclick',()=>{delete layout.kib; applyLayout(); writeJSON(layoutKey,layout);});
$('hsplit').addEventListener('keydown',e=>{
  const step={ArrowUp:24,ArrowDown:-24}[e.key];
  if (!step) return;
  e.preventDefault(); e.stopPropagation();
  layout.kib=Math.min(Math.max((layout.kib||210)+step,130),520);
  applyLayout();
  writeJSON(layoutKey,layout);
});
function setFont(delta) {
  layout.font=Math.min(30,Math.max(11,(layout.font||14)+delta));
  applyLayout();
  writeJSON(layoutKey,layout);
  drawHistory();
}
$('smaller').onclick=()=>setFont(-1);
$('bigger').onclick=()=>setFont(1);
window.addEventListener('resize',applyLayout);
applyLayout();

// Engine settings: threads and hash are chosen here and sent with every search.
const clampThreads=n=>Math.min(Math.max(1,Math.round(Number(n)||1)),serverCfg?serverCfg.cpus:1);
const engineThreads=()=>clampThreads(engineCfg.threads ?? serverCfg.threads);
const engineHash=()=>serverCfg.hash_choices.includes(engineCfg.hash)?engineCfg.hash:serverCfg.hash;
function engineLabel() {
  if (!serverCfg) return;
  const h=engineHash();
  $('engineCfgLabel').textContent=engineThreads()+' CPUs · '+(h>=1024?h/1024+'G':h+'M');
  $('engineCfg').title='Engine settings: '+engineThreads()+' of '+serverCfg.cpus+' cores, '+h+' MB hash';
}
function setThreadsInput(n) {
  $('threads').value=$('threadsRange').value=clampThreads(n);
}
$('threadsRange').oninput=()=>setThreadsInput($('threadsRange').value);
$('threads').onchange=()=>setThreadsInput($('threads').value);
document.querySelectorAll('[data-threads]').forEach(b=>b.onclick=()=>{
  const cpus=serverCfg.cpus, v=b.dataset.threads;
  setThreadsInput(v==='all'?cpus:v==='all-1'?cpus-1:v==='half'?cpus/2:Number(v));
});
$('engineCfg').onclick=()=>{
  if (!serverCfg) {toast('Engine settings are unavailable. Restart serve.py.'); return;}
  for (const id of ['threads','threadsRange']) $(id).max=serverCfg.cpus;
  setThreadsInput(engineThreads());
  $('cpuInfo').textContent='This machine has '+serverCfg.cpus+' cores';
  $('hash').innerHTML=serverCfg.hash_choices.map(h=>'<option value="'+h+'">'+(h>=1024?h/1024+' GB':h+' MB')+'</option>').join('');
  $('hash').value=String(engineHash());
  $('netInfo').textContent=serverCfg.nets.length?'Loaded nets: '+serverCfg.nets.join(', '):'';
  $('engineDialog').showModal();
};
$('engineForm').onsubmit=e=>{
  e.preventDefault();
  engineCfg={threads:clampThreads($('threads').value),hash:Number($('hash').value)};
  writeJSON(engineKey,engineCfg);
  $('engineDialog').close();
  engineLabel();
  paused=false;
  analyse();
};
async function loadConfig() {
  try {
    const r=await fetch('/config');
    if (r.ok) serverCfg=await r.json();
  } catch {}
  engineLabel();
}

async function init() {
  await loadConfig();
  localDirHandle = await loadStoredDirHandle();
  loadStudies();
  let saved;
  try {saved=JSON.parse(localStorage.getItem(storage));} catch {}
  if (Array.isArray(saved?.moves) && await loadGame(saved.fen,saved.moves,{index:saved.index,root:saved.root})) return;
  await loadGame('',[]);
}
window.addEventListener('pagehide',()=>searchRequest?.abort());
window.addEventListener('pageshow',e=>{if (e.persisted) analyse();});
init();
