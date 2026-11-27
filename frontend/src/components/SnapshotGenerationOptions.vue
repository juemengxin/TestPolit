<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { allPages } from '../api'
import { apiErrorMessage } from '../errors'

const props = defineProps<{ projectId: number | null; platform: 'app' | 'web'; disabled: boolean }>()
const modelId = defineModel<number>('modelId')
const skillResourceId = defineModel<number>('skillResourceId')
const models = ref<any[]>([])
const skills = ref<any[]>([])
const caseGeneratorAvailable = ref(false)
const loading = ref(false)
let generation = 0
watch(() => props.projectId, async project => {
  const current = ++generation
  models.value = []
  skills.value = []
  caseGeneratorAvailable.value = false
  modelId.value = undefined
  skillResourceId.value = undefined
  loading.value = false
  if (!project) return
  loading.value = true
  try {
    const [resources, sources] = await Promise.all([
      allPages('resources/', { project }), allPages('entities/', { project, kind: 'skill_source' }),
    ])
    if (current !== generation) return
    models.value = resources.filter((item: any) => item.kind === 'model' && item.enabled && item.mode === 'live' && item.settings?.provider_type !== 'h2o_decisions')
    skills.value = resources.filter((item: any) => item.kind === 'skill' && item.enabled
      && typeof item.settings?.instructions === 'string' && item.settings.instructions.trim())
    caseGeneratorAvailable.value = skills.value.some((item: any) => item.name === 'huace-app-case-generator')
      || sources.some((item: any) => item.config?.manifest?.name === 'huace-app-case-generator')
    modelId.value = models.value[0]?.id
    skillResourceId.value = skills.value[0]?.id
  } catch (error: unknown) {
    if (current === generation) ElMessage.error(apiErrorMessage(error, '加载 SNAP 技能和模型失败'))
  } finally {
    if (current === generation) loading.value = false
  }
}, { immediate: true })
</script>

<template>
  <div class="snapshot-options">
    <el-select v-model="skillResourceId" :disabled="disabled || loading" placeholder="选择当前项目 Skill 管理中的技能"><el-option v-for="skill in skills" :key="skill.id" :value="skill.id" :label="skill.name"/></el-select>
    <el-select v-model="modelId" :disabled="disabled || loading" placeholder="选择支持图片输入的模型"><el-option v-for="model in models" :key="model.id" :value="model.id" :label="model.name"/></el-select>
  </div>
  <p class="snapshot-helper">采集时会使用所选技能分析页面并生成测试功能点；截图会发送至所选模型，请使用测试数据。App 生成用例时还会自动组合 huace-app-case-generator。</p>
  <p v-if="!loading && (!skills.length || !models.length)" class="snapshot-helper">请先在当前项目的 Skill 管理中启用技能，并在模型管理中配置及验证视觉模型。</p>
  <p v-if="!loading && platform === 'app' && !caseGeneratorAvailable" class="snapshot-helper">请在当前项目 Skill 管理中启用 huace-app-case-generator，审核功能点后才能生成用例。</p>
</template>

<style scoped>
.snapshot-options{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:12px 0}.snapshot-options .el-select{width:100%}.snapshot-helper{font-size:12px;color:var(--el-text-color-secondary);line-height:1.6}@media(max-width:760px){.snapshot-options{grid-template-columns:1fr}}
</style>
