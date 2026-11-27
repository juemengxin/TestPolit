<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppRecorder from '../components/AppRecorder.vue'
import ApiRecorder from '../components/ApiRecorder.vue'
import WebRecorder from '../components/WebRecorder.vue'
const route = useRoute(), router = useRouter()
const platform = computed(() => route.query.platform === 'app' ? 'app' : route.query.platform === 'api' ? 'api' : 'web')
const appMode = computed(() => route.query.method === 'video' ? 'video' : route.query.method === 'snapshot' ? 'snapshot' : null)
function select(value: string | number | boolean | undefined) { router.replace({path:'/ui-testing/record',query:{platform:String(value)}}) }
function openAppMode(method: 'video' | 'snapshot') { router.push({path:'/ui-testing/record',query:{platform:'app',method}}) }
</script>
<template>
  <div>
    <div class="recorder-platform"><el-button @click="router.push(platform==='api'?'/api-testing':'/ui-testing?platform='+platform)">返回自动化</el-button><el-radio-group :model-value="platform" @change="select"><el-radio-button value="web">Web 操作录制</el-radio-button><el-radio-button value="app">App 操作录制</el-radio-button><el-radio-button value="api">HTTP(S) 接口录制</el-radio-button></el-radio-group></div>
    <template v-if="platform === 'app'">
      <section v-if="!appMode" class="app-methods">
        <div class="page-heading"><div><h1>App 操作录制</h1><p>选择用例生成方式，进入对应工作台。</p></div></div>
        <div class="method-grid">
          <button type="button" class="panel method-card" @click="openAppMode('video')"><h2>录屏生成用例</h2><p>上传 App 操作录屏，由视觉模型识别操作步骤，生成待复核用例。</p><span>进入录屏生成 →</span></button>
          <button type="button" class="panel method-card" @click="openAppMode('snapshot')"><h2>页面快照采集</h2><p>连接测试设备，采集当前页面，生成并审核功能点，再生成测试用例。</p><span>进入页面快照采集 →</span></button>
        </div>
      </section>
      <template v-else><div class="app-back"><el-button @click="select('app')">返回录制方式选择</el-button></div><AppRecorder :key="appMode" :mode="appMode"/></template>
    </template>
    <ApiRecorder v-else-if="platform === 'api'"/>
    <WebRecorder v-else/>
  </div>
</template>
<style scoped>
.recorder-platform{display:flex;align-items:center;gap:24px;max-width:1180px;margin:0 auto 20px;flex-wrap:wrap}.app-methods,.app-back{max-width:1180px;margin:0 auto}.method-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}.method-card{padding:30px;text-align:left;color:inherit;font:inherit;cursor:pointer;border:1px solid var(--el-border-color);transition:border-color .2s}.method-card:hover,.method-card:focus-visible{border-color:var(--el-color-primary)}.method-card h2{margin:0 0 14px;font-size:20px}.method-card p{line-height:1.8;color:var(--el-text-color-secondary);margin:0 0 24px}.method-card span{color:var(--el-color-primary)}@media(max-width:760px){.method-grid{grid-template-columns:1fr}}
</style>
