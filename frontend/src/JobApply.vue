<script setup>
import { loginPrompts, resumeLabel } from './taskLabels.js'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ArrowRight, Bell, Collection, DataAnalysis, House, List, Setting } from '@element-plus/icons-vue'
import ResumePreview from './ResumePreview.vue'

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
const candidateInfo = ref({ name: '', email: '', phone: '' })
const extraContact = ref({})
const accountMode = ref('manual')
const applying = ref(false)
const taskActionBusy = ref(false)
const taskActionError = ref('')
const documentUrl = ref('')
const result = ref(null)
const resumeTargetRole = ref('')
const resumeJd = ref('')
const resumeJdSource = ref('')
const resumeOptimizing = ref(false)
const resumeError = ref('')
const optimizedResume = ref(null)
const resumePreviewOpen = ref(false)
const resumeCheckLabels = { pagination: '一页简历', format: '版式与信息', fullness: '正文与留白', match: '岗位匹配', spelling: '错别字' }
const resumeCheckStates = { pass: '通过', warning: '待核对', unavailable: '未完成' }
const resumePdfUrl = computed(() => {
  if (!optimizedResume.value || !selectedJob.value) return ''
  const query = new URLSearchParams({ record_id: selectedJob.value.record_id, role: optimizedResume.value.role })
  return `/api/resumes/optimized.pdf?${query}`
})
let resumeRequest = null
let savedResumeRequest = null
const resumePreview = computed(() => optimizedResume.value || {
  name: candidateInfo.value.name || '示例姓名',
  phone: candidateInfo.value.name ? candidateInfo.value.phone : '138 0000 0000',
  email: candidateInfo.value.name ? candidateInfo.value.email : 'name@example.com',
  political_status: candidateInfo.value.political_status,
  resume_status: candidateInfo.value.resume_status,
  resume_website: candidateInfo.value.resume_website,
  resume_photo: candidateInfo.value.resume_photo,
  role: resumeTargetRole.value.trim() || '示例岗位',
  sections: [
    { title: '核心技能', bullets: ['使用 Python 和 FastAPI 开发业务接口。'] },
    { title: '项目经验', entries: [{
      heading: ['运营管理平台', '后端开发', '2025.03–2025.06'],
      details: [
        { label: '', text: '供运营人员集中查询和审核业务订单。' },
        { label: '个人职责', text: '使用 FastAPI 开发订单查询和审核接口。' },
        { label: '项目业绩', text: '交付订单查询、审核接口及联调文档。' },
      ],
    }] },
    { title: '教育背景', entries: [{
      heading: ['示例大学', '本科 · 计算机科学与技术', '2021–2025'], details: [],
    }] },
  ],
})
const tasks = ref({})
const latestFlowTask = ref(null)
const visibleTaskIds = ref({})
const eventStartIndexes = ref({})
const pollTimers = new Map()
const trackedTaskIds = new Set()

const roles = computed(() => selectedJob.value?.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean) || [])
const displayedJobs = computed(() => jobs.value.filter((job) => {
  if (statusFilter.value === 'all') return true
  if (statusFilter.value === 'submitted') return job.applied_roles?.length
  if (statusFilter.value === 'unsuitable') return Object.keys(job.unsuitable_roles || {}).length
  return job.application_status === 'not_submitted' && !Object.keys(job.unsuitable_roles || {}).length
}))
const applicationStatusLabels = { not_submitted: '未投递', partial: '部分已投递', submitted: '已投递', unsuitable: '不合适' }
const rowStatus = (job) => statusFilter.value === 'unsuitable' ? 'unsuitable' : job.application_status
const activeTask = (value) => ['queued', 'running', 'waiting_user'].includes(value?.status)
const task = computed(() => selectedJob.value
  ? tasks.value[selectedJob.value.record_id] || null
  : Object.values(tasks.value).find(activeTask) || null)
const flowTask = computed(() => {
  const current = task.value || latestFlowTask.value
  const recordId = selectedJob.value?.record_id || current?.record_id
  if (recordId && Object.prototype.hasOwnProperty.call(visibleTaskIds.value, recordId)) {
    const visibleId = visibleTaskIds.value[recordId]
    return [task.value, latestFlowTask.value].find((item) => item?.task_id === visibleId) || null
  }
  return current
})
const cardTitle = computed(() => flowTask.value?.opened_role || flowTask.value?.target_role
  || (roles.value.length === 1 ? roles.value[0] : roles.value.length ? `招聘岗位（${roles.value.length}类）` : '招聘岗位'))
const taskEvents = computed(() => {
  if (!flowTask.value) return []
  const allEvents = flowTask.value.events || []
  const recoveryIndex = allEvents.findLastIndex((event) => event.kind === 'user_action'
    && event.title === '用户已确认继续' && event.content === '已确认未投递，继续自动投递')
  const startIndex = Math.max(eventStartIndexes.value[flowTask.value.task_id] || 0, recoveryIndex)
  const events = allEvents.slice(startIndex)
  if (events.length || startIndex > 0) return events
  return [{
    kind: 'agent',
    title: '当前状态', content: flowTask.value.message,
  }]
})
const stepLabels = {
  prepare: '准备投递', parse_flow: '解析投递流程', read_announcement: '读取公告',
  model_parse: '模型解析', open_site: '打开招聘网站', login: '检查登录', wechat_login: '等待微信扫码',
  select_role: '确认岗位', open_form: '打开表单', fill_form: '填写资料', optimize_resume: '优化简历',
  document_link: '等待登记表链接', download_document: '下载登记表',
  shortlist_roles: '初筛岗位名称', read_role_details: '读取岗位详情', rank_roles: '匹配具体岗位',
  submit: '提交并核对', user_action: '等待用户操作', continue: '继续投递',
  recovery_check: '核对投递结果', finished: '任务结束',
}
const currentStepLabel = computed(() => {
  const { status, current_step: step, wait_title } = flowTask.value
  return (status === 'waiting_user' && (wait_title || loginPrompts[step])) || stepLabels[step] || step
})
const eventLabels = {
  agent: '系统', model_request: '系统发送给模型',
  model_response: '模型回复', model_error: '系统错误',
}
const legacyUserActions = new Set(['用户已确认继续', '取消任务', '开始自动投递', '已提交，记录结果'])
function isUserEvent(event) {
  return event.kind === 'user_action' || (event.kind === 'user' && legacyUserActions.has(event.title))
}
function isPromptEvent(event) {
  return !isUserEvent(event) && (event.kind === 'user' || /^等待/.test(event.title) || ['服务重启后待核对', '核对投递结果'].includes(event.title))
}
function eventLabel(event) {
  return isUserEvent(event) ? '我' : eventLabels[event.kind] || '系统'
}
function eventTime(value) {
  return value ? new Date(value).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : ''
}
const taskBusy = computed(() => activeTask(flowTask.value))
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
  if (Object.prototype.hasOwnProperty.call(visibleTaskIds.value, value.record_id)
      && visibleTaskIds.value[value.record_id] !== value.task_id) return
  const previous = tasks.value[value.record_id]
  if (previous?.task_id === value.task_id && !activeTask(previous) && activeTask(value)) return
  const previousStatus = previous?.status
  tasks.value[value.record_id] = value
  if (selectedJob.value?.record_id === value.record_id && value.target_role
      && (!resumeTargetRole.value || resumeTargetRole.value === value.role || resumeTargetRole.value === previous?.target_role || resumeTargetRole.value === roles.value[0])) {
    resumeTargetRole.value = value.target_role
  }
  if (selectedJob.value?.record_id === value.record_id) useSavedRoleDescription(value)
  if (['submitted', 'already_submitted', 'unsuitable'].includes(value.status) && previousStatus !== value.status) {
    updateRoleOutcome(value, value.status, value.message)
    loadJobs(true)
  }
  if (activeTask(value)) trackedTaskIds.add(value.task_id)
  else trackedTaskIds.delete(value.task_id)
  sessionStorage.setItem('openhaven_application_tasks', JSON.stringify([...trackedTaskIds]))
  sessionStorage.removeItem('openhaven_application_task')
}

function updateRoleOutcome({ record_id: recordId, role: requested, opened_role: opened }, status, reason = '') {
  const job = jobs.value.find((item) => item.record_id === recordId)
    || (selectedJob.value?.record_id === recordId ? selectedJob.value : null)
  if (job && requested) {
    const allRoles = job.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean)
    const role = status !== 'unsuitable' && opened && (job.account_assistance || allRoles.includes(opened)) ? opened : requested
    job.applied_roles ||= []
    job.unsuitable_roles ||= {}
    if (status === 'unsuitable') {
      if (job.applied_roles.includes(role)) return
      job.unsuitable_roles = { ...job.unsuitable_roles, [role]: reason }
    } else {
      if (!job.applied_roles.includes(role)) job.applied_roles.push(role)
      delete job.unsuitable_roles[role]
    }
    if (job.applied_roles.length) {
      job.application_status = job.account_assistance || allRoles.every((item) => job.applied_roles.includes(item)) ? 'submitted' : 'partial'
    } else {
      job.application_status = allRoles.length && allRoles.every((item) => Object.hasOwn(job.unsuitable_roles, item))
        ? 'unsuitable' : 'not_submitted'
    }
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
  const currentTask = task.value
  const taskId = currentTask?.task_id
  if (!taskId || taskActionBusy.value) return
  taskActionBusy.value = true
  taskActionError.value = ''
  try {
    const response = await fetch(`/api/applications/${taskId}/${action}`, {
      method: 'POST',
      headers: currentTask.recovery_id ? { 'X-Recovery-Id': currentTask.recovery_id } : {},
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '操作失败')
    if (action === 'resume' && currentTask.current_step === 'recovery_check') {
      eventStartIndexes.value = { ...eventStartIndexes.value, [taskId]: currentTask.events?.length || 0 }
    }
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
      body: JSON.stringify({
        record_id: currentTask.record_id, role: currentTask.role,
        task_id: currentTask.task_id, recovery_id: currentTask.recovery_id,
      }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '状态保存失败')
    updateRoleOutcome(data, 'submitted')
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
    resetResumeResult()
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
  accountMode.value = 'manual'
  extraContact.value = {}
  result.value = null
  taskActionError.value = ''
  resumeTargetRole.value = tasks.value[job.record_id]?.target_role || (job.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean)[0] || '')
  resumeJd.value = ''
  resumeJdSource.value = ''
  useSavedRoleDescription(tasks.value[job.record_id])
  latestFlowTask.value = null
  fetch(`/api/applications/latest?record_id=${encodeURIComponent(job.record_id)}`)
    .then((response) => response.json())
    .then((data) => {
      if (selectedJob.value?.record_id === job.record_id && !data.error) {
        latestFlowTask.value = data.task
        if (data.task?.target_role && (!resumeTargetRole.value || resumeTargetRole.value === data.task.role || resumeTargetRole.value === roles.value[0])) {
          resumeTargetRole.value = data.task.target_role
        }
        useSavedRoleDescription(data.task)
      }
    }).catch(() => {})
}

function roleDescription(value) {
  const title = resumeTargetRole.value.trim()
  const major = selectedJob.value?.major_requirement?.trim()
  const fallback = major && roles.value.length === 1 && roles.value[0] === title ? '专业要求：' + major : ''
  return fallback || value?.target_role_descriptions?.[title] || ''
}

function useSavedRoleDescription(value) {
  const description = roleDescription(value)
  if (resumeJd.value === resumeJdSource.value) {
    resumeJd.value = description
    resumeJdSource.value = description
  }
}

function changeResumeTargetRole() {
  const description = roleDescription(task.value || latestFlowTask.value)
  resumeJd.value = description
  resumeJdSource.value = description
}

function resetResumeResult() {
  resumeRequest?.abort()
  resumeRequest = null
  savedResumeRequest?.abort()
  savedResumeRequest = null
  resumeOptimizing.value = false
  resumeError.value = ''
  optimizedResume.value = null
  resumePreviewOpen.value = false
}

async function loadSavedResume() {
  const recordId = selectedJob.value?.record_id
  const role = resumeTargetRole.value.trim()
  if (!recordId || !role || resumeOptimizing.value) return
  savedResumeRequest?.abort()
  const request = new AbortController()
  savedResumeRequest = request
  try {
    const query = new URLSearchParams({ record_id: recordId, role })
    const response = await fetch(`/api/resumes/optimized?${query}`, { signal: request.signal })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '读取已保存简历失败')
    if (!request.signal.aborted) {
      optimizedResume.value = data.resume
      resumeError.value = ''
    }
  } catch (error) {
    if (!request.signal.aborted) resumeError.value = error.message || '读取已保存简历失败'
  } finally {
    if (savedResumeRequest === request) savedResumeRequest = null
  }
}

watch([() => selectedJob.value?.record_id, () => resumeTargetRole.value.trim()], (_scope, _previous, onCleanup) => {
  resetResumeResult()
  const timer = setTimeout(loadSavedResume, 200)
  onCleanup(() => clearTimeout(timer))
})

function openResumePreview() {
  resumePreviewOpen.value = true
  loadSavedResume()
}

async function generateResume() {
  if (resumeOptimizing.value) return
  savedResumeRequest?.abort()
  const request = new AbortController()
  resumeRequest = request
  resumeOptimizing.value = true
  resumeError.value = ''
  try {
    const response = await fetch('/api/resumes/optimize', {
      method: 'POST',
      signal: request.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ record_id: selectedJob.value.record_id, role: resumeTargetRole.value.trim(), jd_text: resumeJd.value.trim() }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '简历优化失败')
    if (!request.signal.aborted) optimizedResume.value = data
  } catch (error) {
    if (!request.signal.aborted) resumeError.value = error.message || '简历优化失败'
  } finally {
    if (resumeRequest === request) {
      resumeRequest = null
      resumeOptimizing.value = false
    }
  }
}

function downloadOptimizedResume() {
  if (!optimizedResume.value?.docx_base64) return
  const binary = atob(optimizedResume.value.docx_base64)
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0))
  const url = URL.createObjectURL(new Blob([bytes], { type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' }))
  const link = document.createElement('a')
  link.href = url
  link.download = optimizedResume.value.filename
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

async function submitApplication() {
  if (applying.value || taskBusy.value || !selectedJob.value || selectedJob.value.application_status === 'submitted') return
  if (missingInfo.value.length) {
    result.value = { type: 'error', text: `请先在设置中填写${missingInfo.value.map((field) => labels[field] || field).join('、')}` }
    return
  }
  applying.value = true
  result.value = null
  const recordId = selectedJob.value.record_id
  const previousTask = task.value?.record_id === recordId ? task.value
    : latestFlowTask.value?.record_id === recordId ? latestFlowTask.value : null
  visibleTaskIds.value = { ...visibleTaskIds.value, [recordId]: null }
  latestFlowTask.value = null
  try {
    const response = await fetch('/api/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        record_id: selectedJob.value.record_id,
        account_mode: selectedJob.value.account_assistance ? accountMode.value : 'manual',
        contact: extraContact.value,
      }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '投递失败')
    if (selectedJob.value?.record_id === recordId) accountMode.value = 'manual'
    if (data.task_id === previousTask?.task_id) {
      eventStartIndexes.value = { ...eventStartIndexes.value,
        [data.task_id]: previousTask.events?.length || 0 }
    }
    visibleTaskIds.value = { ...visibleTaskIds.value, [recordId]: data.task_id }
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
onUnmounted(() => {
  resumeRequest?.abort()
  savedResumeRequest?.abort()
  for (const timer of pollTimers.values()) clearTimeout(timer)
})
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
          <option value="unsuitable">不合适</option>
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
              <div class="job-row-top"><strong>{{ job.company }}</strong><span class="job-application-status" :class="rowStatus(job)">{{ applicationStatusLabels[rowStatus(job)] }}</span></div>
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
                <span>当前步骤：{{ currentStepLabel }}</span>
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
                <span v-if="task.status === 'waiting_user' && task.auto_resume" class="jobs-note" role="status">正在检测，完成后自动继续</span>
                <el-button v-if="task.status === 'waiting_user' && !['document_link', 'wechat_login'].includes(task.current_step)" :type="task.auto_resume ? 'default' : 'primary'" :loading="taskActionBusy" :disabled="taskActionBusy" @click="taskAction('resume')">{{ resumeLabel(task.current_step) }}</el-button>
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
            <p v-if="!selectedJob.can_apply" class="jobs-warning">该记录没有可用的投递链接，请通过公告确认投递方式。</p>
            <p v-for="(reason, role) in selectedJob.unsuitable_roles" :key="role" class="jobs-warning">{{ role }}（不合适）{{ reason ? ` · ${reason}` : '' }}</p>
            <p v-if="selectedJob.applied_roles?.length" class="jobs-note">已投递岗位：{{ selectedJob.applied_roles.join('、') }}</p>
            <section class="application-flow-result" aria-label="简历优化">
              <div class="application-flow-heading resume-heading">
                <strong>简历优化</strong>
                <el-button size="small" @click="openResumePreview">预览效果</el-button>
              </div>
              <p v-if="!candidateInfo.resume_filename" class="jobs-warning">请先在<a href="/settings/">个人信息</a>中上传基本简历。</p>
              <form v-else class="resume-optimize-form" @submit.prevent="generateResume">
                <label>目标岗位<input v-model="resumeTargetRole" maxlength="150" required @change="changeResumeTargetRole" /></label>
                <label>岗位描述<textarea v-model="resumeJd" maxlength="50000" rows="5" required placeholder="请填写招聘方公布的岗位要求。如果只列了专业，填写专业要求即可。"></textarea></label>
                <el-button type="primary" native-type="submit" :loading="resumeOptimizing">生成优化简历</el-button>
              </form>
              <p v-if="resumeError" class="jobs-error" role="alert">{{ resumeError }}</p>
              <div v-if="optimizedResume" class="resume-result-actions">
                <span role="status">已保存「{{ optimizedResume.role }}」简历</span>
                <el-button @click="downloadOptimizedResume">下载 DOCX</el-button>
                <el-button tag="a" :href="resumePdfUrl" download>下载 PDF</el-button>
              </div>
              <details v-if="optimizedResume?.quality_check" class="resume-check-report" open>
                <summary>简历检查 · {{ resumeCheckStates[optimizedResume.quality_check.status] }}</summary>
                <p v-if="optimizedResume.quality_check.repair_attempts">自动返修 {{ optimizedResume.quality_check.repair_attempts }} 轮</p>
                <p v-if="optimizedResume.quality_check.stop_reason">{{ optimizedResume.quality_check.stop_reason }}</p>
                <div v-for="(check, key) in optimizedResume.quality_check.checks" :key="key" class="resume-check-item">
                  <strong>{{ resumeCheckLabels[key] }} · {{ resumeCheckStates[check.status] }}</strong>
                  <p>{{ check.message }}</p>
                  <ul v-if="check.issues?.length || check.matched?.length || check.gaps?.length">
                    <li v-for="(issue, index) in check.issues" :key="'issue' + index">
                      {{ typeof issue === 'string' ? issue : '「' + issue.original + '」可核对是否应为「' + issue.suggestion + '」' }}
                    </li>
                    <li v-for="(item, index) in check.matched" :key="'matched' + index">
                      {{ item.requirement }} · 简历依据「{{ item.evidence }}」
                    </li>
                    <li v-for="(gap, index) in check.gaps" :key="'gap' + index">简历未体现「{{ gap }}」</li>
                  </ul>
                </div>
              </details>
            </section>
            <form v-if="selectedJob.can_apply" :key="selectedJob.record_id" class="apply-form" @submit.prevent="submitApplication">
              <label v-if="selectedJob.account_assistance && !taskBusy">辽宁交投账号
                <select v-model="accountMode" :disabled="applying || taskBusy">
                  <option value="manual">手动注册或登录</option>
                  <option value="login">已有账号，辅助登录</option>
                  <option value="register">首次注册并登录</option>
                </select>
              </label>
              <p v-if="selectedJob.account_assistance" class="jobs-note">本次仅可报名一次。登录后将比较在线报名列表中的全部开放岗位，选择最匹配的一项投递。请核对网站里的个人简历，系统不会用本地 PDF 覆盖它。</p>
              <p v-if="selectedJob.account_assistance && accountMode !== 'manual'" class="jobs-note">
                {{ accountMode === 'register' ? '仅限未注册用户。系统会填写身份证号、姓名和手机号，请本人确认协议并设置密保。' : '系统会填写身份证号。' }}
                请在招聘网站输入专用密码，最后填写验证码。填完后系统会自动提交。
              </p>
              <p v-if="/^http:\/\//i.test(selectedJob.application_url)" class="jobs-warning">该招聘网站使用 HTTP，登录信息和简历可能以明文传输。请核对投递地址后再开始。<br>{{ selectedJob.application_url }}</p>
              <p class="candidate-info-note">{{ missingInfo.length ? `请先在设置中填写${missingInfo.map((field) => labels[field] || field).join('、')}` : '投递时会自动使用设置中保存的用户信息。' }} <a href="/settings/">编辑用户信息 ↗</a></p>
              <label v-for="field in extraFields" :key="field">{{ labels[field] || field }}
                <input v-model="extraContact[field]" type="text" required />
              </label>
              <el-button type="primary" native-type="submit" :loading="applying" :disabled="taskBusy || selectedJob.application_status === 'submitted'">{{ applying ? '正在启动…' : '开始自动投递' }}</el-button>
            </form>
            <p v-if="selectedJob.can_apply" class="jobs-note">系统会结合职业规划和专业背景匹配岗位，并在浏览器中填写资料。无法确认投递入口或需要上传文件时会暂停。</p>
            <p v-if="result" class="apply-result" :class="result.type" role="status">{{ result.text }}</p>
        </div>
      </div>
    </div>

    <el-dialog v-model="resumePreviewOpen" append-to-body destroy-on-close
      width="min(calc(100% - 24px), 760px)" top="5vh"
      :title="optimizedResume ? '优化简历预览' : '简历模板预览（示例）'">
      <ResumePreview :resume="resumePreview" />
      <template #footer>
        <el-button @click="resumePreviewOpen = false">关闭</el-button>
        <el-button v-if="optimizedResume" type="primary" @click="downloadOptimizedResume">下载 DOCX</el-button>
        <el-button v-if="resumePdfUrl" tag="a" :href="resumePdfUrl" download>下载 PDF</el-button>
      </template>
    </el-dialog>
  </section>
</template>
