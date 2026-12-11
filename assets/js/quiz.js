// Checks the quizzes rendered by _includes/quiz.html

// A question is answered right when the picked options are exactly the correct ones
function isAnsweredRight(options) {
  return options.every((o) => o.picked === o.correct);
}

function scoreQuiz(questions) {
  return questions.filter(isAnsweredRight).length;
}

function setUpQuiz(form) {
  if (form.dataset.ready) return;
  form.dataset.ready = '1';
  const quizId = form.dataset.quizId;
  const fieldsets = Array.from(form.querySelectorAll('fieldset.quiz-question'));
  const score = form.querySelector('.quiz-score');
  let attempts = 0;

  function clearMarks() {
    form.querySelectorAll('.quiz-option').forEach((div) => {
      div.classList.remove('quiz-right', 'quiz-wrong', 'quiz-missed');
    });
    form.querySelectorAll('.quiz-reply, .quiz-verdict').forEach((el) => { el.hidden = true; });
    score.textContent = '';
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    clearMarks();
    const questions = fieldsets.map((fieldset) => {
      const options = Array.from(fieldset.querySelectorAll('.quiz-option')).map((div) => {
        const input = div.querySelector('input');
        return { div, picked: input.checked, correct: input.hasAttribute('data-correct') };
      });
      for (const o of options) {
        if (o.picked) o.div.classList.add(o.correct ? 'quiz-right' : 'quiz-wrong');
        else if (o.correct) o.div.classList.add('quiz-missed');
        const reply = o.div.querySelector('.quiz-reply');
        if (reply && (o.picked || o.correct)) reply.hidden = false;
      }
      const verdict = fieldset.querySelector('.quiz-verdict');
      if (!options.some((o) => o.picked)) {
        verdict.textContent = 'You skipped this one. The right answers are outlined.';
      } else if (isAnsweredRight(options)) {
        verdict.textContent = 'Correct!';
      } else {
        verdict.textContent = 'Not quite. Read the notes under the answers.';
      }
      verdict.hidden = false;
      return options;
    });
    const right = scoreQuiz(questions);
    attempts += 1;
    score.textContent = `You got ${right} of ${questions.length} right.`;
    if (typeof gtag != 'undefined') {
      gtag('event', 'quiz_check', {
        quiz_id: quizId,
        score: right,
        questions: questions.length,
        attempt: attempts,
      });
    }
  });

  // Changing an answer or starting over hides the old results
  form.addEventListener('change', clearMarks);
  form.addEventListener('reset', clearMarks);
}

if (typeof document != 'undefined') {
  document.querySelectorAll('form.quiz').forEach(setUpQuiz);
}
