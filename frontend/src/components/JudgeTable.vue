<script setup lang="ts">
import { computed } from 'vue'
import type { JudgeItem, JudgeResult } from '../types'

const props = defineProps<{
  judge: JudgeResult
}>()

const hasProfile = computed(() => Boolean(props.judge.profile_name))

const title = computed(() => {
  if (!hasProfile.value) {
    return `资格要求清单（未配置企业画像，只列要求不做判断，共 ${props.judge.total} 条）`
  }
  return `资格条件核对（共 ${props.judge.total} 条）`
})

/** 真不满足（红）与信息不足待核实（琥珀）分开：
 * rules.py 中保守档 reason 一律以「待人工核实」开头；画像值明确低于门槛时才直接写「…不满足…」。 */
function verdictClass(item: JudgeItem): string {
  if (item.verdict === '规则明确符合') return 'v-pass'
  if (item.verdict === '倾向符合（需人工核对）') return 'v-likely'
  if (item.reason.includes('不满足') && !item.reason.startsWith('待人工核实')) return 'v-fail'
  return 'v-risk'
}

function slots(item: JudgeItem): Array<[string, string]> {
  const raw: Array<[string, string]> = [
    ['标包', item.package_scope],
    ['对谁', item.subject],
    ['性质', item.clause_type],
    ['门槛', item.operator_value],
    ['前提', item.precondition],
  ]
  return raw.filter(([, v]) => Boolean(v) && v !== '无' && v !== '未标注' && v !== '未抽取到阈值')
}
</script>

<template>
  <div class="judge-card">
    <div class="judge-card-head">
      <b class="judge-title">{{ title }}</b>
      <span v-if="hasProfile" class="tag tag-muted">比对画像：{{ judge.profile_name }}</span>
      <span class="tag tag-muted">规则初筛</span>
    </div>
    <p v-if="!hasProfile" class="judge-profile-hint">
      在 config/company_profile.yaml 填写企业资质后，这里会逐条给出比对结论。
    </p>

    <div v-if="judge.items.length" class="judge-table-wrap">
      <table class="judge-table">
        <thead>
          <tr>
            <th class="col-quote">公告原文</th>
            <th class="col-understand">系统理解</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in judge.items" :key="item.index">
            <td class="col-quote">
              <div v-if="item.heading" class="judge-heading">{{ item.heading }}</div>
              <div class="judge-clause">{{ item.clause }}</div>
            </td>
            <td class="col-understand">
              <div class="judge-verdict-line">
                <span class="judge-badge" :class="verdictClass(item)">{{ item.verdict }}</span>
              </div>
              <p class="judge-reason">{{ item.reason }}</p>
              <div v-if="slots(item).length" class="judge-slots">
                <span v-for="[label, value] in slots(item)" :key="label" class="judge-slot">
                  <i>{{ label }}</i>{{ value }}
                </span>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else class="judge-empty">没在这段文字里识别到明确的资格要求条款。</p>

    <p class="judge-disclaimer">{{ judge.disclaimer }}</p>
  </div>
</template>

<style scoped>
.judge-card {
  margin: 10px 0;
  padding: 12px 14px;
  background: var(--surface-2);
  border: 1px solid var(--line);
  border-left: 3px solid var(--teal);
  border-radius: var(--r-md);
}

.judge-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.judge-title {
  font-size: var(--fs-sm);
  color: var(--ink);
}

.judge-profile-hint {
  margin: 0 0 8px;
  font-size: var(--fs-xs);
  color: var(--ink-3);
}

.judge-table-wrap {
  overflow-x: auto;
}

.judge-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--fs-xs);
  background: var(--surface);
}

.judge-table th,
.judge-table td {
  padding: 8px 10px;
  border: 1px solid var(--line-soft);
  vertical-align: middle;
  text-align: left;
}

.judge-table th {
  background: var(--surface-2);
  font-weight: 600;
  color: var(--ink-2);
}

.judge-table .col-quote {
  width: 52%;
}

.judge-heading {
  font-size: var(--fs-2xs);
  color: var(--ink-3);
  margin-bottom: 4px;
}

.judge-clause {
  color: var(--ink);
  line-height: 1.6;
  word-break: break-word;
}

.judge-verdict-line {
  margin-bottom: 4px;
}

.judge-badge {
  display: inline-block;
  padding: 1px 8px;
  border-radius: var(--r-sm);
  font-size: var(--fs-2xs);
  font-weight: 600;
  line-height: 1.5;
}

.judge-badge.v-pass {
  color: var(--good);
  background: color-mix(in srgb, var(--good) 12%, transparent);
}

.judge-badge.v-likely {
  color: var(--teal);
  background: color-mix(in srgb, var(--teal) 12%, transparent);
}

.judge-badge.v-risk {
  color: var(--warn);
  background: color-mix(in srgb, var(--warn) 14%, transparent);
}

.judge-badge.v-fail {
  color: var(--danger);
  background: color-mix(in srgb, var(--danger) 12%, transparent);
}

.judge-reason {
  margin: 0 0 6px;
  font-size: var(--fs-xs);
  color: var(--ink-2);
  line-height: 1.5;
  word-break: break-word;
}

.judge-slots {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.judge-slot {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 6px;
  font-size: var(--fs-2xs);
  background: var(--surface-2);
  border: 1px solid var(--line-soft);
  border-radius: var(--r-sm);
  color: var(--ink-2);
}

.judge-slot i {
  font-style: normal;
  color: var(--ink-3);
}

.judge-empty {
  margin: 6px 0;
  font-size: var(--fs-xs);
  color: var(--ink-3);
}

.judge-disclaimer {
  margin: 8px 0 0;
  font-size: var(--fs-2xs);
  color: var(--ink-3);
}

@media (max-width: 720px) {
  .judge-table .col-quote {
    width: auto;
  }
}
</style>
