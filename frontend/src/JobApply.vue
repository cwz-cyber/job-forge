<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Bell, Collection, DataAnalysis, House, List, Setting } from '@element-plus/icons-vue'

const jobs = ref([])
const pageParams = new URLSearchParams(window.location.search)
const linkedRecordId = pageParams.get('record_id')
const keyword = ref(pageParams.get('keyword') || '')
const roleKeyword = ref('')
const majorKeyword = ref(linkedRecordId ? '' : '计算机')
const statusFilter = ref(linkedRecordId ? 'all' : 'not_submitted')
const hasMore = ref(false)
const loading = ref(false)
const loadingError = ref('')
const selectedJob = ref(null)
const selectedRole = ref('')
const candidateInfo = ref({ name: '', email: '', phone: '' })
const extraContact = ref({})
const applying = ref(false)
const taskActionBusy = ref(false)
const taskActionError = ref('')
const documentUrl = ref('')
const result = ref(null)
const tasks = ref({})
const latestFlowTask = ref(null)
const pollTimers = new Map()
const trackedTaskIds = new Set()

const roles = computed(() => selectedJob.value?.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean) || [])
const displayedJobs = computed(() => jobs.value.filter((job) => statusFilter.value === 'all' || (statusFilter.value === 'submitted' ? job.application_status !== 'not_submitted' : job.application_status === 'not_submitted')))
const cardTitle = computed(() => selectedRole.value || (roles.value.length === 1 ? roles.value[0] : roles.value.length ? `招聘岗位（${roles.value.length}类）` : '招聘岗位'))
const applicationStatusLabels = { not_submitted: '未投递', partial: '部分已投递', submitted: '已投递' }
const selectedRoleApplied = computed(() => selectedJob.value?.applied_roles?.includes(selectedRole.value) || false)
const activeTask = (value) => ['queued', 'running', 'waiting_user'].includes(value?.status)
const task = computed(() => selectedJob.value
  ? tasks.value[selectedJob.value.record_id] || null
  : Object.values(tasks.value).find(activeTask) || null)
const flowTask = computed(() => task.value || latestFlowTask.value)
const taskEvents = computed(() => {
  if (!flowTask.value) return []
  return flowTask.value.events?.length ? flowTask.value.events : [{
    kind: 'agent',
    title: '当前状态', content: flowTask.value.message,
  }]
})
const stepLabels = {
  prepare: '准备投递', parse_flow: '解析投递流程', read_announcement: '读取公告',
  model_parse: '模型解析', open_site: '打开招聘网站', login: '检查登录',
  select_role: '确认岗位', open_form: '打开表单', fill_form: '填写资料',
  document_link: '等待登记表链接', download_document: '下载登记表',
  rank_roles: '匹配具体岗位', read_role_details: '读取岗位职责',
  submit: '提交并核对', user_action: '等待用户操作', continue: '继续投递',
  recovery_check: '重启后核对', finished: '任务结束',
}
const eventLabels = {
  agent: '系统', model_request: '系统发送给模型',
  model_response: '模型回复', model_error: '系统错误',
}
const legacyUserActions = new Set(['用户已确认继续', '取消任务', '开始自动投递', '已提交，记录结果'])
function isUserEvent(event) {
  return event.kind === 'user_action' || (event.kind === 'user' && legacyUserActions.has(event.title))
}
function isPromptEvent(event) {
  return !isUserEvent(event) && (event.kind === 'user' || ['等待用户操作', '服务重启后待核对'].includes(event.title))
}
function eventLabel(event) {
  return isUserEvent(event) ? '我' : eventLabels[event.kind] || '系统'
}
function eventTime(value) {
  return value ? new Date(value).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : ''
}
const taskBusy = computed(() => activeTask(task.value))
const labels = { name: '姓名', email: '邮箱', phone: '手机号' }
const profileFields = new Set([
  'name', 'phone', 'email', 'id_number', 'gender', 'birth_month', 'ethnicity',
  'native_place', 'exam_origin', 'political_status', 'highest_education',
  'undergraduate_school', 'masters_school', 'doctorate_school',
  'undergraduate_major', 'undergraduate_major_code', 'masters_major', 'masters_major_code',
  'doctorate_major', 'doctorate_major_code', 'highest_education_period',
])
const extraFields = computed(() => (selectedJob.value?.required_fields || []).filter((field) => !profileFields.has(field)))
const missingInfo = computed(() => (selectedJob.value?.required_fields || []).filter((field) => profileFields.has(field) && !candidateInfo.value[field]))
function setTask(value) {
  const previous = tasks.value[value.record_id]
  if (previous?.task_id === value.task_id && !activeTask(previous) && activeTask(value)) return
  const previousStatus = previous?.status
  tasks.value[value.record_id] = value
  if (selectedJob.value?.record_id === value.record_id && !selectedRole.value) selectedRole.value = value.role
  if (['submitted', 'already_submitted'].includes(value.status) && previousStatus !== value.status) {
    addAppliedRole(value.record_id, value.role)
    loadJobs(true)
  }
  if (activeTask(value)) trackedTaskIds.add(value.task_id)
  else trackedTaskIds.delete(value.task_id)
  sessionStorage.setItem('openhaven_application_tasks', JSON.stringify([...trackedTaskIds]))
  sessionStorage.removeItem('openhaven_application_task')
}

function addAppliedRole(recordId, role) {
  const job = jobs.value.find((item) => item.record_id === recordId)
  if (job && role) {
    job.applied_roles ||= []
    if (!job.applied_roles.includes(role)) job.applied_roles.push(role)
    const allRoles = job.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean)
    job.application_status = allRoles.length && allRoles.every((item) => job.applied_roles.includes(item)) ? 'submitted' : 'partial'
  }
}

function scheduleTaskPoll(taskId, delay) {
  clearTimeout(pollTimers.get(taskId))
  pollTimers.set(taskId, setTimeout(() => pollTask(taskId), delay))
}

async function pollTask(taskId) {
  try {
    const response = await fetch(`/api/applications/${taskId}`)
    const data = await response.json()
    if (response.status === 400 && data.error === '投递任务不存在') {
      const previous = Object.values(tasks.value).find((item) => item.task_id === taskId)
      if (previous) setTask({ ...previous, status: 'failed', message: data.error || '任务已失效' })
      else {
        trackedTaskIds.delete(taskId)
        sessionStorage.setItem('openhaven_application_tasks', JSON.stringify([...trackedTaskIds]))
      }
      return
    }
    if (!response.ok) throw new Error(data.error || '任务状态读取失败')
    setTask(data)
  } catch (error) {
    result.value = { type: 'error', text: error.message || '任务状态读取失败' }
  }
  if (trackedTaskIds.has(taskId)) scheduleTaskPoll(taskId, 1500)
}

async function taskAction(action) {
  const taskId = task.value?.task_id
  if (!taskId || taskActionBusy.value) return
  taskActionBusy.value = true
  taskActionError.value = ''
  try {
    const response = await fetch(`/api/applications/${taskId}/${action}`, { method: 'POST' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '操作失败')
    setTask(data)
    clearTimeout(pollTimers.get(taskId))
    if (trackedTaskIds.has(taskId)) scheduleTaskPoll(taskId, 300)
  } catch (error) {
    taskActionError.value = error.message || '操作失败'
  } finally {
    taskActionBusy.value = false
  }
}

async function provideDocumentUrl() {
  const taskId = task.value?.task_id
  if (!taskId || taskActionBusy.value) return
  taskActionBusy.value = true
  taskActionError.value = ''
  try {
    const response = await fetch(`/api/applications/${taskId}/document-url`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: documentUrl.value.trim() }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '链接提交失败')
    documentUrl.value = ''
    setTask(data)
    scheduleTaskPoll(taskId, 300)
  } catch (error) {
    taskActionError.value = error.message || '链接提交失败'
  } finally {
    taskActionBusy.value = false
  }
}

async function confirmRecoveredApplication() {
  const currentTask = task.value
  if (!currentTask || taskActionBusy.value) return
  taskActionBusy.value = true
  taskActionError.value = ''
  try {
    const response = await fetch('/api/applications/mark-submitted', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ record_id: currentTask.record_id, role: currentTask.role }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '状态保存失败')
    addAppliedRole(data.record_id, data.role)
    await pollTask(currentTask.task_id)
  } catch (error) {
    taskActionError.value = error.message || '状态保存失败'
  } finally {
    taskActionBusy.value = false
  }
}

async function loadJobs(preserveSelection = false) {
  const previousJob = preserveSelection === true ? selectedJob.value : null
  loading.value = true
  loadingError.value = ''
  if (!previousJob) {
    selectedJob.value = null
    result.value = null
  }
  try {
    const params = new URLSearchParams({ limit: '20' })
    if (keyword.value.trim()) params.set('keyword', keyword.value.trim())
    if (roleKeyword.value.trim()) params.set('role_keyword', roleKeyword.value.trim())
    if (majorKeyword.value.trim()) params.set('major_keyword', majorKeyword.value.trim())
    params.set('status', statusFilter.value)
    const response = await fetch(`/api/jobs?${params}`)
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '岗位读取失败')
    jobs.value = data.jobs
    if (previousJob) selectedJob.value = data.jobs.find((job) => job.record_id === previousJob.record_id) || previousJob
    else if (linkedRecordId) {
      const linkedJob = data.jobs.find((job) => job.record_id === linkedRecordId)
      if (linkedJob) selectJob(linkedJob)
    }
    hasMore.value = data.has_more
  } catch (error) {
    jobs.value = []
    loadingError.value = error.message || '无法连接本地服务'
  } finally {
    loading.value = false
  }
}

function selectJob(job) {
  selectedJob.value = job
  selectedRole.value = tasks.value[job.record_id]?.role || ''
  extraContact.value = {}
  result.value = null
  taskActionError.value = ''
  latestFlowTask.value = null
  fetch(`/api/applications/latest?record_id=${encodeURIComponent(job.record_id)}`)
    .then((response) => response.json())
    .then((data) => {
      if (selectedJob.value?.record_id === job.record_id && !data.error) latestFlowTask.value = data.task
    }).catch(() => {})
}

async function submitApplication() {
  if (!selectedJob.value || !selectedRole.value) {
    result.value = { type: 'error', text: '请选择岗位' }
    return
  }
  if (missingInfo.value.length) {
    result.value = { type: 'error', text: `请先在设置中填写${missingInfo.value.map((field) => labels[field] || field).join('、')}` }
    return
  }
  applying.value = true
  result.value = null
  try {
    const response = await fetch('/api/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        record_id: selectedJob.value.record_id,
        role: selectedRole.value,
        contact: extraContact.value,
      }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '投递失败')
    setTask(data)
    if (trackedTaskIds.has(data.task_id)) scheduleTaskPoll(data.task_id, 300)
  } catch (error) {
    result.value = { type: 'error', text: error.message || '投递失败' }
  } finally {
    applying.value = false
  }
}

onMounted(() => {
  loadJobs()
  fetch('/api/candidate-info').then((response) => response.json()).then((data) => {
    if (!data.error) candidateInfo.value = data
  }).catch(() => {})
  let savedTaskIds = []
  try { savedTaskIds = JSON.parse(sessionStorage.getItem('openhaven_application_tasks') || '[]') } catch { savedTaskIds = [] }
  if (!Array.isArray(savedTaskIds)) savedTaskIds = []
  const oldTaskId = sessionStorage.getItem('openhaven_application_task')
  if (oldTaskId) savedTaskIds.push(oldTaskId)
  for (const taskId of new Set(savedTaskIds.filter((id) => typeof id === 'string' && id))) {
    trackedTaskIds.add(taskId)
    pollTask(taskId)
  }
  fetch('/api/applications/active').then((response) => response.json()).then((data) => {
    for (const item of data.tasks || []) {
      if (trackedTaskIds.has(item.task_id)) continue
      setTask(item)
      pollTask(item.task_id)
    }
  }).catch(() => {})
})
onUnmounted(() => { for (const timer of pollTimers.values()) clearTimeout(timer) })
</script>

<template>
  <section id="jobs" class="jobs-workspace">
    <aside class="jobs-sidebar" aria-label="工作台导航">
      <a class="brand jobs-brand" href="/" aria-label="OpenHaven 首页">
        <span class="brand-mark" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
        <span>OpenHaven</span>
      </a>
      <p class="jobs-sidebar-caption">工作空间</p>
      <nav class="jobs-side-nav" aria-label="页面导航">
        <a href="/"><el-icon><House /></el-icon><span>首页</span></a>
        <a href="/jobs/" class="active" aria-current="page"><el-icon><List /></el-icon><span>岗位投递</span></a>
        <a href="/pending/"><el-icon><Bell /></el-icon><span>待用户操作</span></a>
        <a href="/settings/"><el-icon><Setting /></el-icon><span>设置</span></a>
      </nav>
      <p class="jobs-sidebar-caption jobs-sidebar-group">了解 OpenHaven</p>
      <nav class="jobs-side-nav" aria-label="其他页面">
        <a href="/#workflows"><el-icon><Collection /></el-icon><span>功能场景</span></a>
        <a href="/#process"><el-icon><DataAnalysis /></el-icon><span>工作方式</span></a>
      </nav>
      <div class="jobs-sidebar-bottom"><span class="sidebar-status-dot"></span> 岗位数据来自飞书多维表格</div>
    </aside>

    <div class="jobs-list-pane">
      <div class="jobs-list-heading">
        <div><span class="jobs-overline">JOB APPLICATIONS</span><h1>岗位投递</h1></div>
        <span class="jobs-count">{{ displayedJobs.length }}</span>
      </div>
      <form class="jobs-search" @submit.prevent="loadJobs">
        <input v-model="keyword" aria-label="搜索公司名称" placeholder="搜索公司名称" />
        <input v-model="roleKeyword" aria-label="搜索招聘岗位" placeholder="搜索招聘岗位" />
        <input v-model="majorKeyword" aria-label="搜索专业要求" placeholder="搜索专业要求" />
        <el-button type="primary" native-type="submit" :loading="loading">搜索</el-button>
      </form>
      <label class="jobs-status-filter">投递状态
        <select v-model="statusFilter" aria-label="筛选投递状态" @change="loadJobs">
          <option value="not_submitted">未投递</option>
          <option value="submitted">已投递（含部分已投递）</option>
          <option value="all">全部</option>
        </select>
      </label>
      <p class="jobs-search-hint">专业搜索按表中的“专业要求”文本匹配。</p>
      <div class="jobs-list-scroll">
          <p v-if="loading" class="jobs-note">正在读取飞书岗位…</p>
          <p v-else-if="loadingError" class="jobs-error">{{ loadingError }}。请确认本地 API 已启动。</p>
          <template v-else>
            <p v-if="!displayedJobs.length" class="jobs-note">没有找到岗位。</p>
            <button v-for="job in displayedJobs" :key="job.record_id" type="button" class="job-row" :class="{ active: selectedJob?.record_id === job.record_id }" @click="selectJob(job)">
              <div class="job-row-top"><strong>{{ job.company }}</strong><span class="job-application-status" :class="job.application_status">{{ applicationStatusLabels[job.application_status] }}</span></div>
              <p :title="job.roles">{{ job.roles }}</p>
              <small class="job-apply-mode">{{ !job.can_apply ? '需人工投递' : job.application_mode === 'guided' ? '可尝试自动投递' : '可自动投递' }}</small>
              <small v-if="job.major_requirement" class="job-major" :title="job.major_requirement">专业：{{ job.major_requirement }}</small>
              <small>{{ job.locations.join('、') || '地点未注明' }} · {{ job.deadline || '截止时间未注明' }}</small>
            </button>
            <p v-if="hasMore" class="jobs-note">当前显示前 20 条；可用公司、岗位或专业条件缩小范围。</p>
          </template>
      </div>
    </div>

    <div class="jobs-detail-pane">
      <div class="jobs-detail-toolbar"><span>岗位详情</span><a href="/">返回首页 <el-icon><ArrowRight /></el-icon></a></div>
      <div class="jobs-detail-scroll">
        <div v-if="!selectedJob" class="jobs-empty">
          <span class="jobs-empty-icon"><el-icon><List /></el-icon></span>
          <strong>选择一个岗位开始</strong>
          <p>从岗位列表选择机会，查看详情并投递简历。</p>
        </div>
        <div v-else class="jobs-detail-content">
            <article class="job-detail-card" aria-label="岗位信息">
              <div class="job-card-head">
                <div><span class="job-card-kicker">岗位信息</span><h2>{{ cardTitle }}</h2><p>{{ selectedJob.company }}</p></div>
                <span class="job-card-status" :class="selectedJob.application_status">{{ applicationStatusLabels[selectedJob.application_status] }}</span>
              </div>
              <div class="job-card-tags">
                <span v-if="selectedJob.cohorts.length">{{ selectedJob.cohorts.join('、') }}</span>
                <span v-if="selectedJob.locations.length">{{ selectedJob.locations.join('、') }}</span>
                <span>截止：{{ selectedJob.deadline || '未注明' }}</span>
              </div>
              <div class="job-card-field"><strong>招聘岗位</strong><p>{{ selectedJob.roles }}</p></div>
              <div v-if="selectedJob.major_requirement" class="job-card-field"><strong>专业要求</strong><p>{{ selectedJob.major_requirement }}</p></div>
              <div v-if="selectedJob.announcement_url" class="job-card-footer"><a :href="selectedJob.announcement_url" target="_blank" rel="noopener noreferrer">查看招聘公告 ↗</a></div>
            </article>
            <section v-if="flowTask" class="task-conversation" aria-label="投递过程">
              <div class="task-conversation-heading">
                <h3>投递过程</h3>
                <span>当前步骤：{{ stepLabels[flowTask.current_step] || flowTask.current_step }}</span>
              </div>
              <div class="task-conversation-list">
                <article v-for="(event, index) in taskEvents" :key="index" class="task-event" :class="[event.kind, { 'user-action': isUserEvent(event), 'system-prompt': isPromptEvent(event) }]">
                  <div class="task-event-meta"><strong>{{ eventLabel(event) }}</strong><time v-if="event.time">{{ eventTime(event.time) }}</time></div>
                  <div class="task-event-bubble">
                    <details v-if="event.kind === 'model_request' || event.kind === 'model_response'">
                      <summary>{{ event.title }} · 查看完整内容</summary>
                      <pre>{{ event.content }}</pre>
                    </details>
                    <template v-else><strong>{{ event.title }}</strong><p>{{ event.content }}</p></template>
                  </div>
                </article>
              </div>
              <div v-if="flowTask.documents?.length" class="task-conversation-files">
                <a v-for="document in flowTask.documents" :key="document.id" :href="document.url" download>{{ document.filename }} ↓</a>
              </div>
              <div v-if="task && taskBusy" class="task-conversation-actions">
                <form v-if="task.status === 'waiting_user' && task.current_step === 'document_link'" class="task-document-link" @submit.prevent="provideDocumentUrl">
                  <input v-model="documentUrl" type="url" required placeholder="粘贴登记表的 HTTPS 下载链接" aria-label="登记表下载链接" />
                  <el-button type="primary" native-type="submit" :loading="taskActionBusy">下载并填写</el-button>
                </form>
                <el-button v-if="task.status === 'waiting_user' && task.current_step !== 'document_link'" type="primary" :loading="taskActionBusy" :disabled="taskActionBusy" @click="taskAction('resume')">{{ task.current_step === 'recovery_check' ? '已确认未投递，继续自动投递' : '我已完成，继续自动投递' }}</el-button>
                <el-button v-if="task.status === 'waiting_user' && task.current_step === 'recovery_check'" :disabled="taskActionBusy" @click="confirmRecoveredApplication">已提交，记录结果</el-button>
                <el-button :disabled="taskActionBusy" @click="taskAction('cancel')">取消任务</el-button>
              </div>
              <p v-if="taskActionError" class="task-conversation-error" role="alert">{{ taskActionError }}</p>
            </section>
            <section v-if="flowTask?.application_flow?.method" class="application-flow-result" aria-label="投递流程解析结果">
              <div class="application-flow-heading"><strong>投递流程解析</strong><span>来源：{{ flowTask.flow_source_type === 'announcement' ? '招聘公告' : '投递链接' }}</span></div>
              <p>投递方式：{{ flowTask.application_flow.method }}</p>
              <ol v-if="flowTask.application_flow.steps?.length"><li v-for="(step, index) in flowTask.application_flow.steps" :key="index">{{ step.text }}<small>原文依据：{{ step.evidence }}</small></li></ol>
              <p v-if="flowTask.application_flow.note" class="jobs-warning">{{ flowTask.application_flow.note }}</p>
            </section>
            <p v-if="!selectedJob.can_apply" class="jobs-warning">该记录没有可用的 HTTPS 投递链接，请通过公告确认投递方式。</p>
            <div class="detail-status-control">
              <label>投递岗位
                <select v-model="selectedRole"><option value="" disabled>请选择具体岗位</option><option v-for="role in roles" :key="role" :value="role">{{ role }}</option></select>
              </label>
              <span v-if="selectedRole" class="detail-status" :class="{ submitted: selectedRoleApplied }">{{ selectedRoleApplied ? '已投递' : '待投递' }}</span>
            </div>
            <p v-if="selectedJob.applied_roles?.length" class="jobs-note">已投递岗位：{{ selectedJob.applied_roles.join('、') }}</p>
            <form v-if="selectedJob.can_apply" :key="selectedJob.record_id" class="apply-form" @submit.prevent="submitApplication">
              <p class="candidate-info-note">{{ missingInfo.length ? `请先在设置中填写${missingInfo.map((field) => labels[field] || field).join('、')}` : '投递时会自动使用设置中保存的用户信息。' }} <a href="/settings/">编辑用户信息 ↗</a></p>
              <label v-for="field in extraFields" :key="field">{{ labels[field] || field }}
                <input v-model="extraContact[field]" type="text" required />
              </label>
              <el-button type="primary" native-type="submit" :loading="applying" :disabled="taskBusy || selectedRoleApplied">{{ applying ? '正在启动…' : '开始自动投递' }}</el-button>
            </form>
            <p v-if="selectedJob.can_apply" class="jobs-note">开始后会打开本机浏览器，自动填写可识别的资料字段。宽泛岗位类别会结合个人资料中的职业规划选择具体岗位；无法确认的入口和文件上传会暂停。</p>
            <p v-if="result" class="apply-result" :class="result.type" role="status">{{ result.text }}</p>
        </div>
      </div>
    </div>
  </section>
</template>
