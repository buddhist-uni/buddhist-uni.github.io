import { test, expect } from '@playwright/test';

test('a radio quiz marks right and wrong answers', async ({ page }) => {
  await page.goto('/courses/imagery/intro');
  const quiz = page.locator('form.quiz');
  const questions = quiz.locator('fieldset.quiz-question');
  await expect(questions).toHaveCount(2);
  await expect(quiz.locator('input[type="radio"]')).toHaveCount(8);
  await expect(quiz.locator('.quiz-reply:visible')).toHaveCount(0);

  await questions.nth(0).getByLabel('influenced each other').check();
  await questions.nth(1).getByLabel('The Pāṭika Sutta').check();
  await quiz.getByRole('button', { name: 'Check my answers' }).click();

  await expect(questions.nth(0).locator('.quiz-verdict')).toHaveText('Correct!');
  await expect(questions.nth(1).locator('.quiz-verdict')).toContainText('Not quite');
  await expect(questions.nth(1).locator('.quiz-wrong')).toContainText('Pāṭika');
  await expect(questions.nth(1).locator('.quiz-missed')).toContainText('Jātaka');
  // The notes under the picked answers and the missed right answer
  await expect(quiz.locator('.quiz-reply:visible')).toHaveCount(3);
  await expect(quiz.locator('.quiz-score')).toHaveText('You got 1 of 2 right.');

  // Changing an answer hides the old results
  await questions.nth(1).getByLabel('The Jātaka Commentary').check();
  await expect(quiz.locator('.quiz-verdict:visible')).toHaveCount(0);
  await expect(quiz.locator('.quiz-score')).toHaveText('');
  await quiz.getByRole('button', { name: 'Check my answers' }).click();
  await expect(quiz.locator('.quiz-score')).toHaveText('You got 2 of 2 right.');

  await quiz.getByRole('button', { name: 'Start over' }).click();
  await expect(quiz.locator('input:checked')).toHaveCount(0);
  await expect(quiz.locator('.quiz-reply:visible')).toHaveCount(0);
});

test('a question with several right answers uses checkboxes', async ({ page }) => {
  await page.goto('/courses/imagery/tanha');
  const question = page.locator('form.quiz fieldset.quiz-question').nth(1);
  await expect(question.locator('input[type="checkbox"]')).toHaveCount(4);
  await expect(question.locator('.quiz-hint')).toHaveText('Choose all that apply.');

  await question.getByLabel('3', { exact: true }).check();
  await page.getByRole('button', { name: 'Check my answers' }).click();
  await expect(question.locator('.quiz-verdict')).toContainText('Not quite');
  await expect(question.locator('.quiz-missed')).toHaveCount(2);
});
