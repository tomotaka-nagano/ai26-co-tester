<script setup lang="ts">
import { computed, reactive } from 'vue'
import type { ScenarioQuestion } from '../api'

const props = defineProps<{ questions: ScenarioQuestion[]; disabled: boolean }>()
const emit = defineEmits<{ submit: [answers: Record<string, string>] }>()
const selections = reactive<Partial<Record<string, number>>>({})
const customAnswers = reactive<Record<string, string>>({})
const answers = computed(() => Object.fromEntries(props.questions.map(({ question_id: id, options }) => {
  const choice = selections[id]
  const answer = options.length === 0 || choice === -1
    ? customAnswers[id]?.trim()
    : choice === undefined ? undefined : options[choice]
  return [id, answer ?? '']
})))
const remaining = computed(() => Object.values(answers.value).filter((answer) => !answer).length)

function submit() {
  if (!props.disabled && remaining.value === 0) emit('submit', answers.value)
}
</script>

<template>
  <form class="questions-panel" aria-labelledby="questions-title" @submit.prevent="submit">
    <div class="questions-heading">
      <h3 id="questions-title">要求の確認</h3>
      <span role="status">未回答 {{ remaining }} / {{ questions.length }} 件</span>
    </div>
    <p>テスト内容に影響する曖昧さや矛盾があります。各項目に回答してください。</p>
    <fieldset v-for="(item, index) in questions" :key="item.question_id" :disabled="disabled">
      <legend>{{ index + 1 }}. {{ item.question }}</legend>
      <p class="question-source">
        <strong>{{ item.kind === 'contradiction' ? '矛盾' : '曖昧' }}</strong>
        {{ item.requirement }}
      </p>
      <label v-for="(option, optionIndex) in item.options" :key="optionIndex" class="answer-choice">
        <input v-model="selections[item.question_id]" type="radio" :name="item.question_id" :value="optionIndex" />
        {{ option }}
      </label>
      <label v-if="item.options.length" class="answer-choice">
        <input v-model="selections[item.question_id]" type="radio" :name="item.question_id" :value="-1" />
        自由入力
      </label>
      <label v-if="!item.options.length || selections[item.question_id] === -1" class="custom-answer">
        回答を入力
        <textarea v-model="customAnswers[item.question_id]" rows="2" required></textarea>
      </label>
    </fieldset>
    <button class="primary" type="submit" :disabled="disabled || remaining > 0">回答を送信して見直す</button>
  </form>
</template>
