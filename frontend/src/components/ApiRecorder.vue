<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'
import { apiErrorMessage } from '../errors'
import { useWorkspace } from '../store'
import Icon from './Icon.vue'

type CaptureSession = {
  id: string
  project: number
  status: string
  allowed_hosts: string[]
  resource_filter: string
  port: number
  proxy_host: string
  capture_count: number
  error: string
  entity?: number
  artifact_id?: number | null
  created_at?: string
  finished_at?: string | null
}

const workspace = useWorkspace()
const session = ref<CaptureSession>()
const history = ref<CaptureSession[]>([])
const targetHosts = ref('')
const clientHost = ref('127.0.0.1')
const resourceFilter = ref('api-only')
const busy = ref(false)
const caBusy = ref(false)
const result = ref<{ artifact?: { id: number; name: string } | null; request_count: number }>()
const isRecording = computed(() => session.value?.status === 'recording')
const proxyAddress = computed(() => session.value ? `${clientHost.value.trim() || session.value.proxy_host}:${session.value.port}` : '')
let pollTimer: number | undefined
let disposed = false

async function refresh() {
  if (!workspace.projectId || !workspace.canEdit) {
    session.value = undefined
    return
  }
  const { data } = await api.get('network-recordings/current/', {
    params: { project: workspace.projectId },
    suppressGlobalErrorToast: true,
  })
  session.value = data?.id ? data : undefined
  if (session.value?.proxy_host && clientHost.value === '127.0.0.1') clientHost.value = session.value.proxy_host
}

async function refreshHistory() {
  if (!workspace.projectId || !workspace.canEdit) {
    history.value = []
    return
  }
  const { data } = await api.get('network-recordings/history/', {
    params: { project: workspace.projectId },
    suppressGlobalErrorToast: true,
  })
  history.value = Array.isArray(data) ? data : []
}

async function poll() {
  if (disposed) return
  if (!busy.value) {
    await refresh().catch(() => {})
    await refreshHistory().catch(() => {})
  }
  if (!disposed) pollTimer = window.setTimeout(poll, isRecording.value ? 2500 : 5000)
}

watch(() => [workspace.projectId, workspace.canEdit], () => {
  session.value = undefined
  history.value = []
  void refresh().catch(() => {})
  void refreshHistory().catch(() => {})
})
onMounted(() => { void poll() })
onUnmounted(() => { disposed = true; window.clearTimeout(pollTimer) })

async function start() {
  if (!workspace.projectId || !workspace.canEdit) return
  const allowedHosts = targetHosts.value.split(/\r?\n/).map(host => host.trim()).filter(Boolean)
  if (!allowedHosts.length) {
    ElMessage.warning('请填写目标白名单中的主机地址')
    return
  }
  busy.value = true
  try {
    const { data } = await api.post('network-recordings/start/', {
      project: workspace.projectId,
      allowed_hosts: allowedHosts,
      resource_filter: resourceFilter.value,
    }, { suppressGlobalErrorToast: true })
    session.value = data
    if (data.proxy_host) clientHost.value = data.proxy_host
    result.value = undefined
    ElMessage.success('接口代理已启动；请配置测试客户端代理后执行安全的测试操作')
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '接口录制代理启动失败'))
  } finally { busy.value = false }
}

async function downloadCertificate() {
  if (!session.value) return
  caBusy.value = true
  try {
    const { data } = await api.get(`network-recordings/${session.value.id}/certificate/`, {
      responseType: 'blob',
      suppressGlobalErrorToast: true,
    })
    const downloadUrl = URL.createObjectURL(data)
    const link = document.createElement('a')
    link.href = downloadUrl
    link.download = 'testpilot-mitmproxy-ca-cert.pem'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000)
    ElMessage.info('证书已下载；请仅在专用测试设备上按系统指引手动信任，平台不会自动安装')
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, 'CA 公共证书暂不可用，请稍后重试'))
  } finally { caBusy.value = false }
}

async function copyProxyAddress() {
  try {
    await navigator.clipboard.writeText(proxyAddress.value)
    ElMessage.success('已复制代理地址')
  } catch {
    ElMessage.warning('浏览器未授权剪贴板，请手动复制代理地址')
  }
}

async function finish() {
  if (!session.value) return
  busy.value = true
  try {
    const { data } = await api.post(`network-recordings/${session.value.id}/finish/`, undefined, {
      suppressGlobalErrorToast: true,
    })
    result.value = data
    session.value = data.session
    await refreshHistory().catch(() => {})
    ElMessage.success(`接口流量已保存到网络录制记录，共 ${data.request_count} 条请求`)
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '结束接口录制失败'))
  } finally { busy.value = false }
}

async function downloadCapture(artifactId?: number | null) {
  if (!artifactId) return
  try {
    const { data } = await api.get(`artifacts/${artifactId}/download/`, {
      responseType: 'blob',
      suppressGlobalErrorToast: true,
    })
    const downloadUrl = URL.createObjectURL(data)
    const link = document.createElement('a')
    link.href = downloadUrl
    link.download = 'raw01.json'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000)
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '脱敏流量文件下载失败'))
  }
}

function formatTime(value?: string | null) {
  return value ? new Date(value).toLocaleString('zh-CN') : '—'
}

async function cancel() {
  if (!session.value) return
  try {
    await ElMessageBox.confirm('取消将删除本次未保存的流量文件和临时 CA 私钥。', '取消接口录制', { type: 'warning' })
  } catch { return }
  busy.value = true
  try {
    await api.post(`network-recordings/${session.value.id}/cancel/`, undefined, {
      suppressGlobalErrorToast: true,
    })
    session.value = undefined
    ElMessage.info('已取消接口录制，未保存流量')
  } catch (error: unknown) {
    ElMessage.error(apiErrorMessage(error, '取消接口录制失败'))
  } finally { busy.value = false }
}
</script>

<template>
  <div class="api-recorder">
    <div class="page-heading">
      <div>
        <div class="heading-eyebrow">HTTP / HTTPS TRAFFIC CAPTURE</div>
        <h1><Icon name="Connection"/>接口流量录制</h1>
        <p>通过受限 HTTP(S) 代理采集测试请求和响应，结束后保存为独立网络录制记录。</p>
      </div>
      <el-tag v-if="isRecording" type="danger" effect="dark">录制中 · {{session?.capture_count || 0}} 条</el-tag>
      <el-tag v-else-if="session?.status === 'saved'" type="success">已保存</el-tag>
    </div>

    <el-alert v-if="!workspace.canEdit" type="warning" :closable="false" title="当前账号没有项目编辑权限，无法开始接口录制。"/>

    <section v-if="!isRecording" class="panel capture-setup">
      <div class="recorder-section-title"><span class="recorder-step">1</span><div><h3>配置录制范围</h3><p>每行填写一个已经加入 TESTPILOT_ALLOWED_TARGETS 的主机名或精确端口地址。</p></div></div>
      <el-form label-position="top" :disabled="busy || !workspace.canEdit || session?.status === 'error'">
        <el-form-item label="目标主机白名单">
          <el-input v-model="targetHosts" type="textarea" :rows="3" placeholder="api.example.test&#10;https://service.example.test:8443"/>
        </el-form-item>
        <el-form-item label="流量过滤">
          <el-select v-model="resourceFilter" class="filter-select">
            <el-option label="仅接口（推荐）" value="api-only"/>
            <el-option label="排除常见静态资源" value="static"/>
            <el-option label="全部 HTTP(S) 流量" value="off"/>
          </el-select>
        </el-form-item>
        <el-button type="primary" :loading="busy" :disabled="!workspace.projectId || !workspace.canEdit" @click="start"><Icon name="VideoCamera"/>开始接口录制</el-button>
      </el-form>
    </section>

    <template v-if="isRecording && session">
      <section class="panel proxy-instructions">
        <div class="recorder-section-title"><span class="recorder-step">2</span><div><h3>连接测试客户端</h3><p>仅让可信的测试设备在本次录制期间使用这个代理地址。</p></div></div>
        <el-form label-position="top">
          <el-form-item label="客户端可访问的 TestPilot 主机名或 IP">
            <el-input v-model="clientHost" placeholder="127.0.0.1 或 TestPilot 主机的局域网 IP"/>
          </el-form-item>
        </el-form>
        <div class="proxy-address"><span>HTTP 代理</span><code>{{proxyAddress}}</code><el-button text @click="copyProxyAddress">复制</el-button></div>
        <div class="allowlist-tags"><el-tag v-for="host in session.allowed_hosts" :key="host" effect="plain">{{host}}</el-tag></div>
        <el-alert v-if="session.proxy_host === '127.0.0.1' || session.proxy_host === 'localhost'" type="warning" :closable="false" title="当前代理默认只发布到本机回环地址；手机无法连接。管理员需将 TESTPILOT_RECORDING_PROXY_BIND 设置为 0.0.0.0，并将可访问主机地址配置到 TESTPILOT_RECORDING_PROXY_PUBLIC_HOST 后重启 Docker。"/>
        <div class="certificate-row"><el-button :loading="caBusy" @click="downloadCertificate">下载 CA 公共证书</el-button><span>HTTPS 解密需要在测试设备上手动信任；平台不会安装系统证书。启用证书固定的 App 可能无法被代理解密。</span></div>
      </section>
      <section class="panel capture-live">
        <div class="live-count"><strong>{{session.capture_count || 0}}</strong><span>已捕获请求</span></div>
        <div class="capture-summary"><p>仅记录白名单主机；Authorization、Cookie、密码、Token 等字段会脱敏。请求/响应正文上限 256 KB，二进制正文不保存。</p><p>完成后点击“结束并保存”；点击取消会删除未保存流量和临时 CA 私钥。</p></div>
        <div class="capture-actions"><el-button type="danger" :loading="busy" @click="finish">结束并保存</el-button><el-button :disabled="busy" @click="cancel">取消录制</el-button></div>
      </section>
    </template>

    <section v-if="result" class="panel capture-result">
      <el-result icon="success" title="接口流量已保存" :sub-title="`${result.request_count} 条请求；已保存到网络录制记录`"/>
      <el-button v-if="result.artifact" type="primary" @click="downloadCapture(result.artifact.id)">下载脱敏流量 JSON</el-button>
    </section>

    <section class="panel capture-history">
      <h3>网络录制记录</h3>
      <el-empty v-if="!history.length" description="暂无已保存的录制记录" :image-size="64"/>
      <el-table v-else :data="history" size="small" stripe>
        <el-table-column label="录制时间" min-width="180">
          <template #default="scope">{{formatTime(scope.row.finished_at || scope.row.created_at)}}</template>
        </el-table-column>
        <el-table-column label="目标主机" min-width="220">
          <template #default="scope">{{scope.row.allowed_hosts.join('、')}}</template>
        </el-table-column>
        <el-table-column prop="capture_count" label="请求数" width="90"/>
        <el-table-column label="文件" width="170">
          <template #default="scope">
            <el-button v-if="scope.row.artifact_id" link type="primary" @click="downloadCapture(scope.row.artifact_id)">下载 raw01.json</el-button>
            <span v-else class="muted">无可下载文件</span>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <section class="panel recorder-notes">
      <h3>录制流程</h3>
      <ol>
        <li>目标服务管理员先将精确主机名加入 TESTPILOT_ALLOWED_TARGETS。</li>
        <li>启动代理；本机客户端使用显示的地址，手机录制需管理员先发布 Docker 代理端口到可信局域网。</li>
        <li>如需 HTTPS 解密，在专用测试设备上手动信任本次会话 CA 公共证书，然后运行测试操作。</li>
        <li>结束保存后，记录会保存在本页“网络录制记录”中；脱敏的 raw01.json 可从记录中下载，不会创建知识文档。</li>
      </ol>
      <el-alert type="warning" :closable="false" title="请使用测试账号和测试数据。不要录制真实用户流量；保存的请求仍可能包含业务数据，只有项目成员可访问。"/>
      <el-alert v-if="session?.status === 'error'" type="error" :closable="false" :title="session.error || '代理进程已结束，请重新开始录制。'"><template #default><el-button size="small" @click="cancel">清理失败会话并重试</el-button></template></el-alert>
    </section>
  </div>
</template>

<style scoped>
.api-recorder{max-width:1100px;margin:0 auto}.page-heading h1{display:flex;align-items:center;gap:10px}.capture-setup,.proxy-instructions,.capture-live,.capture-result,.capture-history,.recorder-notes{padding:24px;margin:18px 0}.recorder-section-title{display:flex;gap:14px;margin-bottom:18px}.recorder-section-title h3,.recorder-notes h3,.capture-history h3{margin:2px 0 14px}.recorder-section-title p{margin:0;color:var(--el-text-color-secondary);font-size:13px}.recorder-step{display:grid;place-items:center;flex:none;width:30px;height:30px;border-radius:50%;background:#eef0ff;color:#5c60cf;font-weight:700}.filter-select{width:100%;max-width:420px}.proxy-address{display:flex;align-items:center;gap:14px;padding:14px;background:var(--el-fill-color-light);border-radius:8px}.proxy-address code{font-size:16px;color:var(--el-color-primary);font-weight:700}.allowlist-tags{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0}.certificate-row{display:flex;align-items:center;gap:12px;margin-top:16px}.certificate-row span,.capture-summary,.muted{color:var(--el-text-color-secondary);font-size:13px;line-height:1.7}.live-count{display:flex;align-items:baseline;gap:10px}.live-count strong{font-size:36px;color:var(--el-color-primary)}.capture-actions{display:flex;gap:10px;margin-top:18px}.recorder-notes ol{padding-left:22px;line-height:2;color:var(--el-text-color-regular)}.capture-result{text-align:center}@media(max-width:700px){.proxy-address,.certificate-row{align-items:flex-start;flex-direction:column}}
</style>
