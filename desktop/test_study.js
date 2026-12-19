'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const Study = require('../trapdoor/web/study.js');

function add(study, moves, san) {
  return study.add({moves:moves.split(' '), labels:san.split(' ')});
}

test('replaying a known branch preserves its continuation and all siblings', () => {
  const study = new Study();
  add(study, 'd2d4 d7d5', 'd4 d5');
  add(study, 'g1f3 g8f6', 'Nf3 Nf6');
  add(study, 'e2e4 e7e5', 'e4 e5');
  const path = add(study, 'e2e4', 'e4');
  study.select(path);
  assert.equal(study.line[1].san, 'e5');
  assert.equal(study.isVariation(0), false);
  assert.equal(study.isVariation(1), true);
  study.promote(1);
  assert.equal(study.isVariation(1), false);
  assert.equal(study.notation(0), '1. e4 (1. d4 d5) (1. Nf3 Nf6) 1... e5');
  assert.deepEqual(Study.paths(study.notation(0)), [['e4','e5'], ['d4','d5'], ['Nf3','Nf6']]);
});

test('nested variations start before the move they replace', () => {
  const text = '[Event "Test"]\n1.d4 d5 (1...Nf6 2.c4 (2.Nc3) e6) (1...c5 $1) 2.Bf4 {idea} *';
  assert.deepEqual(Study.paths(text), [['d4','d5','Bf4'], ['d4','Nf6','c4','e6'],
                                       ['d4','Nf6','Nc3'], ['d4','c5']]);
  for (const invalid of ['(d4)', 'e4 ()', 'e4 (d4', 'e4 d4)', 'e4 e5 ((d5))'])
    assert.throws(()=>Study.paths(invalid));
});

test('free promotions share the turn, including Black to move from a FEN', () => {
  const study = new Study();
  add(study, 'c2c2q c2d3 f6e6', 'c2=Q Qd3 Ke6');
  add(study, 'c2c2q c2d2', 'c2=Q Qd2');
  assert.equal(study.notation(25), '13... c2=Q Qd3 (13... Qd2) 14. Ke6');
  assert.deepEqual(Study.paths(study.notation(25)), [['c2=Q','Qd3','Ke6'], ['c2=Q','Qd2']]);
});
