<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { allPages, api } from '../api'
import { apiErrorMessage } from '../errors'

type Point = { name: string; operation?: string; data?: string; expected: string; covered_elements?: string[]; review_status?: string }
const props = defineProps<{
  projectId: number | null; platform: 'app' | 'web'; snapshots: any[]; points: Point[];
  disabled: boolean; reviewingIndex: number | null; modelId?: number; generateUrl: string; saveUrl?: string;
  sessionId?: string; latestOnly?: boolean;
}>()
const emit = defineEmits<{ approve: [index: number]; saved: [result: any] }>()
const generating = defineModel<boolean>('generating', { default: false })
const skills = ref<any[]>([]), skillId = ref<number>()
const generatingIndex = ref<number>()
const savingIndex = ref<number>()
const results = ref<Record<number, {artifact_url: string}>>({})
const screenshotUrls = ref<Record<number, string>>({})
let screenshotGeneration = 0
let generation = 0
const generatorName = computed(() => props.platform === 'app' ? 'huace-app-case-generator' : 'huace-web-case-generator')
watch(() => [props.projectId, props.platform] as const, async ([project, platform]) => {
  const current = ++generation
  skills.value = []; skillId.value = undefined; results.value = {}
  if (!project || platform === 'app') return
  try {
    const sources = await allPages('resources/', {project})
    if (current !== generation) return
    skills.value = sources.filter((item: any) => item.kind === 'skill' && item.enabled
      && item.name === 'huace-web-case-generator'
      && typeof item.settings?.instructions === 'string' && item.settings.instructions.trim())
    skillId.value = skills.value[0]?.id
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '加载用例生成技能失败'))
  }
}, {immediate:true})
watch(() => [props.generateUrl, props.sessionId], () => { results.value = {} })
watch(() => props.snapshots.map(snapshot => `${snapshot.snapshot_index}:${snapshot.screenshot_artifact_id || ''}`).join('|'), async () => {
  const current = ++screenshotGeneration
  Object.values(screenshotUrls.value).forEach(url => URL.revokeObjectURL(url))
  screenshotUrls.value = {}
  const captured = props.snapshots.filter(snapshot => Number.isInteger(snapshot.snapshot_index)
    && (snapshot.screenshot_artifact_id || snapshot.draft_screenshot_artifact_id))
  await Promise.all(captured.map(async snapshot => {
    try {
      const artifactId = snapshot.screenshot_artifact_id || snapshot.draft_screenshot_artifact_id
      const {data} = await api.get(`artifacts/${artifactId}/download/?inline=1`, {responseType: 'blob'})
      if (current === screenshotGeneration) screenshotUrls.value[snapshot.snapshot_index] = URL.createObjectURL(data)
    } catch {
      // A deleted screenshot should not block point review or case generation.
    }
  }))
}, {immediate:true})
onBeforeUnmount(() => {
  screenshotGeneration++
  Object.values(screenshotUrls.value).forEach(url => URL.revokeObjectURL(url))
})
const rows = computed(() => {
  let offset = 0
  const allRows = props.snapshots.map(snapshot => {
    const length = snapshot.point_count
    const indices = Number.isInteger(length) && length > 0
      ? Array.from({length}, (_, i) => offset + i).filter(i => i < props.points.length)
      : props.points.map((point, i) => String(snapshot.point_name || '').split('；').includes(point.name) ? i : -1).filter(i => i >= 0)
    offset += Number.isInteger(length) && length > 0 ? length : indices.length
    const allPoints = indices.map(index => ({...props.points[index]!, index}))
    const points = props.platform === 'app'
      ? allPoints.filter(point => point.review_status !== 'approved')
      : allPoints
    return {...snapshot, points, approved:allPoints.length > 0 && allPoints.every(point => point.review_status === 'approved'),
      hiddenApprovedCount:allPoints.length - points.length}
  })
  return props.latestOnly ? allRows.slice(-1) : allRows
})
async function generate(row: any) {
  const selectedSkillId = props.platform === 'app' ? row.skill_source_id || row.skill_resource_id : skillId.value
  if (generating.value || !row.approved || !selectedSkillId || !props.modelId) return
  generating.value = true
  generatingIndex.value = row.snapshot_index
  try {
    const payload: Record<string, unknown> = {
      session_id: props.sessionId, snapshot_index: row.snapshot_index,
      model_id: props.modelId,
    }
    if (props.platform === 'app') {
      if (row.skill_source_id) payload.skill_source_id = row.skill_source_id
    } else {
      payload.case_skill_resource_id = selectedSkillId
    }
    const {data} = await api.post(props.generateUrl, payload, {suppressGlobalErrorToast:true})
    results.value[row.snapshot_index] = data
    ElMessage.success('功能用例草稿已生成，请在 UI 自动化用例列表复核并配置执行')
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '生成用例失败'))
  } finally {
    generating.value = false
    generatingIndex.value = undefined
  }
}
async function saveSnapshot(row: any) {
  if (!props.saveUrl || row.saved_to_module !== false || savingIndex.value !== undefined) return
  savingIndex.value = row.snapshot_index
  try {
    const {data} = await api.post(props.saveUrl, {session_id:props.sessionId, snapshot_index:row.snapshot_index},
      {suppressGlobalErrorToast:true})
    emit('saved', data)
    ElMessage.success('功能点已保存到测试用例功能点列表')
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '保存功能点失败'))
  } finally {
    savingIndex.value = undefined
  }
}
</script>

<template>
  <div v-if="snapshots.length" class="snapshot-review">
    <div v-if="platform === 'web'" class="case-settings">
      <el-select v-model="skillId" :disabled="disabled || generating" placeholder="选择功能点用例生成技能"><el-option v-for="skill in skills" :key="skill.id" :value="skill.id" :label="skill.name"/></el-select>
      <span>按已审核功能点和所选 Web 用例技能生成，自动覆盖所有功能点。</span>
    </div>
    <p v-else class="helper">采集时选择的项目技能会用于页面分析；用例生成自动组合 App 用例生成技能。</p>
    <p v-if="platform === 'web' && !skills.length" class="helper">请先在当前项目 Skill 管理中启用 {{generatorName}}。</p>
    <el-table :data="rows" size="small" max-height="600">
      <el-table-column prop="snapshot_index" label="#" width="54"/>
      <el-table-column prop="module" label="模块" min-width="90"/>
      <el-table-column prop="func" label="功能点" min-width="100"/>
      <el-table-column label="描述" min-width="180"><template #default="{row}">{{row.desc || '—'}}</template></el-table-column>
      <el-table-column label="已生成测试功能点 / 审核" min-width="360">
        <template #default="{row}">
          <div v-for="point in row.points" :key="point.index" class="point-row">
            <div>
              <strong>{{point.name}}</strong>
              <p v-if="point.operation"><b>操作：</b>{{point.operation}}</p>
              <p v-if="point.data"><b>数据：</b>{{point.data}}</p>
              <p><b>预期：</b>{{point.expected || '未填写预期结果'}}</p>
              <p v-if="point.covered_elements?.length"><b>覆盖元素：</b>{{point.covered_elements.join('、')}}</p>
            </div>
            <el-button size="small" :loading="reviewingIndex === point.index" :disabled="disabled || generating || reviewingIndex !== null || point.review_status === 'approved'" @click="emit('approve', point.index)">{{point.review_status === 'approved' ? '已审核' : '审核'}}</el-button>
          </div>
          <span v-if="platform === 'app' && row.approved">本次采集的功能点均已审核</span>
          <span v-else-if="platform === 'app' && row.hiddenApprovedCount">已收起 {{row.hiddenApprovedCount}} 个已审核功能点</span>
          <details v-if="row.page_analysis || screenshotUrls[row.snapshot_index]" class="snapshot-evidence">
            <summary>查看采集截图与页面分析</summary>
            <el-image v-if="screenshotUrls[row.snapshot_index]" :src="screenshotUrls[row.snapshot_index]" fit="contain" class="snapshot-preview"/>
            <div v-if="row.page_analysis" class="snapshot-analysis">
              <p v-if="row.page_analysis.interface_desc"><b>界面：</b>{{row.page_analysis.interface_desc}}</p>
              <p v-if="row.page_analysis.layout_desc"><b>布局：</b>{{row.page_analysis.layout_desc}}</p>
              <p v-if="row.page_analysis.elements_desc?.length"><b>可见元素：</b>{{row.page_analysis.elements_desc.map((item: any) => item.name).join('、')}}</p>
            </div>
          </details>
          <span v-if="!row.points.length && !(platform === 'app' && row.approved)">未关联到有效功能点，请重新采集</span>
          <p v-if="platform === 'app' && !row.skill_source_id && !row.skill_resource_id" class="helper">此快照未记录所用技能，请重新采集页面</p>
        </template>
      </el-table-column>
      <el-table-column label="操作" min-width="190">
        <template #default="{row}">
          <el-tag v-if="row.saved_to_module && row.point_count" size="small" type="success">已保存到功能点</el-tag>
          <el-button v-else-if="saveUrl && row.point_count" size="small" :loading="savingIndex === row.snapshot_index" :disabled="disabled || generating || row.saved_to_module !== false" @click="saveSnapshot(row)">保存功能点</el-button>
          <el-button type="primary" size="small" :loading="generatingIndex === row.snapshot_index" :disabled="disabled || generating || reviewingIndex !== null || !row.approved || (platform === 'app' ? (!row.skill_source_id && !row.skill_resource_id) : !skillId) || !modelId" @click="generate(row)">生成用例</el-button>
          <p v-if="!row.approved" class="helper">请先审核本次采集的全部功能点</p>
          <div v-if="results[row.snapshot_index]" class="generated-result">
            <span>用例草稿已生成</span>
            <a :href="results[row.snapshot_index]?.artifact_url">下载 Markdown</a>
            <router-link :to="`/ui-testing?platform=${platform}`" target="_blank">查看用例</router-link>
          </div>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.case-settings{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:16px 0}.case-settings .el-select{min-width:250px;max-width:400px}.case-settings>span,.helper{font-size:12px;color:var(--el-text-color-secondary)}.point-row{display:flex;align-items:center;gap:8px;padding:10px 0;border-bottom:1px solid var(--el-border-color-lighter)}.point-row>div{flex:1;min-width:120px}.point-row p{margin:5px 0 0;line-height:1.6}.point-row p b{font-weight:600;color:var(--el-text-color-regular)}.snapshot-evidence{margin:10px 0;color:var(--el-text-color-secondary)}.snapshot-evidence summary{cursor:pointer;font-size:12px}.snapshot-preview{display:block;width:min(360px,100%);height:260px;margin:10px 0;border:1px solid var(--el-border-color-lighter);border-radius:8px;background:var(--el-fill-color-light)}.snapshot-analysis{font-size:12px;line-height:1.6}.snapshot-analysis p{margin:4px 0}.generated-result{display:flex;gap:8px;flex-direction:column;margin-top:10px}
</style>
