const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

// Load quiz.js into a sandbox with no document, so only the checking functions run
const quizSrc = fs.readFileSync(path.join(__dirname, '..', 'quiz.js'), 'utf-8');
const sandbox = {};
vm.createContext(sandbox);
vm.runInContext(quizSrc + '\nthis.isAnsweredRight = isAnsweredRight;\nthis.scoreQuiz = scoreQuiz;\n', sandbox);
const { isAnsweredRight, scoreQuiz } = sandbox;

const opt = (picked, correct) => ({ picked, correct });

describe('isAnsweredRight', () => {
  it('accepts the one correct option of a radio question', () => {
    assert.equal(isAnsweredRight([opt(false, false), opt(true, true), opt(false, false)]), true);
  });
  it('rejects a wrong option', () => {
    assert.equal(isAnsweredRight([opt(true, false), opt(false, true)]), false);
  });
  it('rejects a question left blank', () => {
    assert.equal(isAnsweredRight([opt(false, false), opt(false, true)]), false);
  });
  it('needs every correct option of a checkbox question', () => {
    assert.equal(isAnsweredRight([opt(true, true), opt(false, true), opt(false, false)]), false);
    assert.equal(isAnsweredRight([opt(true, true), opt(true, true), opt(false, false)]), true);
  });
  it('rejects a checkbox question with an extra wrong option', () => {
    assert.equal(isAnsweredRight([opt(true, true), opt(true, true), opt(true, false)]), false);
  });
});

describe('scoreQuiz', () => {
  it('counts the questions answered right', () => {
    const right = [opt(true, true), opt(false, false)];
    const wrong = [opt(false, true), opt(true, false)];
    assert.equal(scoreQuiz([right, wrong, right]), 2);
    assert.equal(scoreQuiz([]), 0);
  });
});
