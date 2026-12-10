<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Collection, DataAnalysis, House, List, Setting } from '@element-plus/icons-vue'

const jobs = ref([])
const keyword = ref('')
const roleKeyword = ref('')
const majorKeyword = ref('计算机')
const statusFilter = ref('not_submitted')
const hasMore = ref(false)
const loading = ref(false)
const loadingError = ref('')
const selectedJob = ref(null)
const selectedRole = ref('')
const candidateInfo = ref({ name: '', email: '', phone: '' })
const extraContact = ref({})
const applying = ref(false)
const markingSubmitted = ref(false)
const result = ref(null)
const tasks = ref({})
const articleUrl = ref('')
const articleJobId = ref('')
const articleInputOpen = ref(false)
const articleTask = ref(null)
const articleError = ref('')
const articleStarting = ref(false)
const pollTimers = new Map()
const trackedTaskIds = new Set()
let articlePollTimer = null

const roles = computed(() => selectedJob.value?.roles.split(/[,，、;；\n]+/).map((item) => item.trim()).filter(Boolean) || [])
const displayedJobs = computed(() => jobs.value.filter((job) => statusFilter.value === 'all' || (statusFilter.value === 'submitted' ? job.application_status !== 'not_submitted' : job.application_status === 'not_submitted')))
const applicationStatusLabels = { not_submitted: '未投递', partial: '部分已投递', submitted: '已投递' }
const selectedRoleApplied = computed(() => selectedJob.value?.applied_roles?.includes(selectedRole.value) || false)
const activeTask = (value) => ['queued', 'running', 'waiting_user'].includes(value?.status)
const task = computed(() => selectedJob.value
  ? tasks.value[selectedJob.value.record_id] || null
  : Object.values(tasks.value).find(activeTask) || null)
const taskBusy = computed(() => activeTask(task.value))
const articleBusy = computed(() => ['queued', 'running', 'waiting_user'].includes(articleTask.value?.status))
const articlePolling = computed(() => ['queued', 'running'].includes(articleTask.value?.status))
const articleVisible = computed(() => selectedJob.value?.record_id === articleJobId.value)
const articleQrGateway = computed(() => Boolean(
  articleTask.value?.images?.length && articleTask.value?.title?.includes('二维码') && articleTask.value?.content?.includes('微信')
))
const labels = { name: '姓名', email: '邮箱', phone: '手机号' }
const profileFields = new Set([
  'name', 'phone', 'email', 'id_number', 'gender', 'birth_month', 'ethnicity',
  'native_place', 'political_status', 'highest_education',
  'undergraduate_school', 'masters_school', 'doctorate_school',
  'undergraduate_major', 'undergraduate_major_code', 'masters_major', 'masters_major_code',
  'doctorate_major', 'doctorate_major_code', 'highest_education_period',
])
const extraFields = computed(() => (selectedJob.value?.required_fields || []).filter((field) => !profileFields.has(field)))
const missingInfo = computed(() => (selectedJob.value?.required_fields || []).filter((field) => profileFields.has(field) && !candidateInfo.value[field]))
const taskLabels = {
  queued: '准备中', running: '自动投递中', waiting_user: '待用户操作',
  submitted: '投递成功', already_submitted: '已投递', unverified: '待核实',
  failed: '投递失败', cancelled: '已取消',
}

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

function setArticleTask(value) {
  articleTask.value = value
  sessionStorage.setItem('openhaven_article_task', value.task_id)
  if (value.url && selectedJob.value?.record_id === articleJobId.value) articleUrl.value = value.url
}

async function pollArticle() {
  if (!articleTask.value?.task_id) return
  try {
    const response = await fetch(`/api/articles/${articleTask.value.task_id}`)
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '页面状态读取失败')
    setArticleTask(data)
  } catch (error) {
    articleError.value = error.message || '页面状态读取失败'
  }
  if (articlePolling.value) articlePollTimer = setTimeout(pollArticle, 5000)
}

async function startArticle(url, fromJob = false) {
  const recordId = selectedJob.value?.record_id
  if (!recordId) return
  articleError.value = ''
  articleStarting.value = true
  articleJobId.value = recordId
  articleTask.value = null
  sessionStorage.removeItem('openhaven_article_task')
  try {
    const response = await fetch('/api/articles/read', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fromJob ? { record_id: recordId } : { url }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '无法启动投递链接读取')
    setArticleTask(data)
    sessionStorage.setItem('openhaven_article_job', recordId)
    articleInputOpen.value = false
    clearTimeout(articlePollTimer)
    if (articlePolling.value) articlePollTimer = setTimeout(pollArticle, 300)
  } catch (error) {
    articleError.value = error.message || '无法启动投递链接读取'
  } finally {
    articleStarting.value = false
  }
}

async function articleAction(action) {
  articleError.value = ''
  try {
    const response = await fetch(`/api/articles/${articleTask.value.task_id}/${action}`, { method: 'POST' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '操作失败')
    setArticleTask(data)
    clearTimeout(articlePollTimer)
    if (articlePolling.value) articlePollTimer = setTimeout(pollArticle, 300)
  } catch (error) {
    articleError.value = error.message || '操作失败'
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
  if (!taskId) return
  try {
    const response = await fetch(`/api/applications/${taskId}/${action}`, { method: 'POST' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '操作失败')
    setTask(data)
    clearTimeout(pollTimers.get(taskId))
    if (trackedTaskIds.has(taskId)) scheduleTaskPoll(taskId, 300)
  } catch (error) {
    result.value = { type: 'error', text: error.message || '操作失败' }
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
  articleError.value = ''
  articleInputOpen.value = false
  articleUrl.value = articleJobId.value === job.record_id && articleTask.value?.url
    ? articleTask.value.url : articleSource(job)
}

async function markSubmitted() {
  if (!selectedJob.value || !selectedRole.value) return
  markingSubmitted.value = true
  result.value = null
  try {
    const response = await fetch('/api/applications/mark-submitted', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ record_id: selectedJob.value.record_id, role: selectedRole.value }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '状态保存失败')
    addAppliedRole(data.record_id, data.role)
    result.value = { type: 'success', text: `${data.role}已标记为已投递` }
    await loadJobs(true)
  } catch (error) {
    result.value = { type: 'error', text: error.message || '状态保存失败' }
  } finally {
    markingSubmitted.value = false
  }
}

function articleSource(job) {
  return [job?.application_url, job?.announcement_url].find((url) => {
    try {
      const parsed = new URL(url)
      return parsed.protocol === 'https:'
    } catch {
      return false
    }
  }) || ''
}

function openArticleReader() {
  if (articleBusy.value || articleStarting.value) return
  const source = articleSource(selectedJob.value)
  articleUrl.value = source
  articleInputOpen.value = !source
  if (source) startArticle(source, true)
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
  const articleTaskId = sessionStorage.getItem('openhaven_article_task')
  if (articleTaskId) {
    articleJobId.value = sessionStorage.getItem('openhaven_article_job') || ''
    articleTask.value = { task_id: articleTaskId, status: 'running', message: '正在恢复文章读取状态' }
    pollArticle()
  }
})
onUnmounted(() => { for (const timer of pollTimers.values()) clearTimeout(timer); clearTimeout(articlePollTimer) })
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
        <div v-if="task" id="application-status" class="application-task" :class="task.status" role="status">
          <div><strong>{{ taskLabels[task.status] || task.status }}</strong><p>{{ task.message }}</p><small v-if="task.company">{{ task.company }} · {{ task.role }}</small></div>
          <div class="task-actions">
            <el-button v-if="task.status === 'waiting_user'" type="primary" @click="taskAction('resume')">{{ task.current_step === 'recovery_check' ? '已确认未投递，继续自动投递' : '我已完成，继续自动投递' }}</el-button>
            <el-button v-if="taskBusy" @click="taskAction('cancel')">取消任务</el-button>
          </div>
        </div>
        <div v-if="!selectedJob" class="jobs-empty">
          <span class="jobs-empty-icon"><el-icon><List /></el-icon></span>
          <strong>选择一个岗位开始</strong>
          <p>从岗位列表选择机会，查看详情并投递简历。</p>
        </div>
        <div v-else class="jobs-detail-content">
            <div class="detail-head"><span class="section-kicker">APPLICATION</span><h3>{{ selectedJob.company }}</h3></div>
            <div class="detail-meta"><span>届次：{{ selectedJob.cohorts.join('、') || '未注明' }}</span><span>地点：{{ selectedJob.locations.join('、') || '未注明' }}</span><span>截止：{{ selectedJob.deadline || '未注明' }}</span></div>
            <p class="detail-roles">招聘岗位：{{ selectedJob.roles }}</p>
            <p v-if="selectedJob.major_requirement" class="detail-roles">专业要求：{{ selectedJob.major_requirement }}</p>
            <div class="detail-links"><a v-if="selectedJob.announcement_url" :href="selectedJob.announcement_url" target="_blank" rel="noopener noreferrer">查看公告 ↗</a><el-button type="primary" plain :loading="articleStarting && articleVisible" :disabled="articleBusy || articleStarting" @click="openArticleReader">解析投递流程</el-button><a v-if="selectedJob.application_url" :href="selectedJob.application_url" target="_blank" rel="noopener noreferrer">打开投递链接 ↗</a></div>
            <section v-if="articleInputOpen || (articleVisible && (articleTask || articleError)) || ((articleBusy || articleStarting) && !articleVisible)" class="article-inline" aria-label="投递流程解析">
              <form v-if="articleInputOpen" class="wechat-read-form" @submit.prevent="startArticle(articleUrl.trim())">
                <input v-model="articleUrl" type="url" required aria-label="微信公众号文章链接" placeholder="粘贴 https://mp.weixin.qq.com/s/…" />
                <el-button type="primary" native-type="submit" :loading="articleStarting" :disabled="articleBusy">开始解析</el-button>
              </form>
              <p v-if="articleInputOpen" class="jobs-note">该岗位未提供可读取的 HTTPS 链接，可手动填写公众号文章链接。需要验证时，在打开的浏览器完成后点“继续读取”。</p>
              <p v-if="(articleBusy || articleStarting) && !articleVisible" class="jobs-note">其他岗位的解析任务正在进行，请先回到该岗位完成或取消任务。</p>
              <p v-if="articleVisible && articleError" class="jobs-error" role="alert">{{ articleError }}</p>
              <div v-if="articleVisible && articleTask && articleTask.status !== 'completed'" class="application-task" :class="articleTask.status" role="status">
                <div><strong>{{ { queued: '准备中', running: '解析中', waiting_user: '待用户验证', completed: '解析完成', failed: '解析失败', cancelled: '已取消' }[articleTask.status] || articleTask.status }}</strong><p>{{ articleTask.message }}</p><small v-if="articleTask.read_method">读取方式：{{ articleTask.read_method === 'webfetch' ? 'WebFetch' : '浏览器' }}</small></div>
                <div class="task-actions">
                  <el-button v-if="articleTask.status === 'waiting_user'" type="primary" @click="articleAction('resume')">我已完成，继续读取</el-button>
                  <el-button v-if="articleBusy" @click="articleAction('cancel')">取消</el-button>
                </div>
              </div>
              <div v-if="articleVisible && articleTask?.status === 'completed'" class="wechat-article-result">
                <p class="jobs-note">解析来源：{{ articleTask.url === selectedJob.application_url ? '投递链接' : articleTask.url === selectedJob.announcement_url ? '公告链接' : '手动链接' }} <a :href="articleTask.url" target="_blank" rel="noopener noreferrer">打开来源 ↗</a></p>
                <div v-if="articleQrGateway" class="qr-gateway">
                  <img :src="articleTask.images[0]" alt="投递页面二维码" />
                  <div><strong>当前只读取到扫码入口</strong><p>招聘网站要求在微信中扫码并授权。扫码后的岗位及报名内容尚未读取，下面的流程只依据当前入口页。</p></div>
                </div>
                <div v-if="articleTask.application_flow" class="wechat-flow">
                  <strong>投递流程 · {{ articleTask.application_flow.method }}<span v-if="articleTask.application_flow.parser === 'llm'">（大模型解析）</span></strong>
                  <ol v-if="articleTask.application_flow.steps?.length"><li v-for="(step, index) in articleTask.application_flow.steps" :key="index">{{ step.text }}<small>原文依据：{{ step.evidence }}</small></li></ol>
                  <p v-else class="jobs-note">投递页面中未识别到明确步骤，请核对下方原文。</p>
                  <p v-if="articleTask.application_flow.note" class="jobs-warning">{{ articleTask.application_flow.note }}</p>
                </div>
                <h3>{{ articleTask.title || '投递页面' }}</h3>
                <strong>页面正文</strong>
                <div v-if="articleTask.content" class="source-content">{{ articleTask.content }}</div>
                <p v-else class="jobs-note">该页面没有可提取的正文，请查看下方图片或打开来源链接。</p>
                <div v-if="articleTask.links?.length"><strong>页面链接</strong><a v-for="link in articleTask.links" :key="link.url" :href="link.url" target="_blank" rel="noopener noreferrer">{{ link.text || link.url }} ↗</a></div>
                <div v-if="articleTask.images?.length"><strong>页面图片（{{ articleTask.images.length }}）</strong><a v-for="(imageUrl, index) in articleTask.images" :key="imageUrl" class="source-image-link" :href="imageUrl" target="_blank" rel="noopener noreferrer"><img :src="imageUrl" :alt="`页面图片 ${index + 1}`" loading="lazy" /><span>查看原图 {{ index + 1 }} ↗</span></a><p v-if="articleTask.image_ocr_note" class="jobs-warning">{{ articleTask.image_ocr_note }}</p><template v-if="articleTask.image_texts?.length"><strong>图片识别文字（请核对原图）</strong><pre v-for="item in articleTask.image_texts" :key="item.index">图片 {{ item.index }}：
{{ item.text }}</pre></template></div>
              </div>
            </section>
            <p v-if="!selectedJob.can_apply" class="jobs-warning">该记录没有可用的 HTTPS 链接，请通过公告确认投递方式。</p>
            <div class="detail-status-control">
              <label>投递岗位
                <select v-model="selectedRole"><option value="" disabled>请选择具体岗位</option><option v-for="role in roles" :key="role" :value="role">{{ role }}</option></select>
              </label>
              <span v-if="selectedRole" class="detail-status" :class="{ submitted: selectedRoleApplied }">{{ selectedRoleApplied ? '已投递' : '待投递' }}</span>
              <el-button type="primary" plain :loading="markingSubmitted" :disabled="!selectedRole || selectedRoleApplied || (taskBusy && task?.current_step !== 'recovery_check')" @click="markSubmitted">标记为已投递</el-button>
            </div>
            <p v-if="selectedJob.applied_roles?.length" class="jobs-note">已投递岗位：{{ selectedJob.applied_roles.join('、') }}</p>
            <form v-if="selectedJob.can_apply" :key="selectedJob.record_id" class="apply-form" @submit.prevent="submitApplication">
              <p class="candidate-info-note">{{ missingInfo.length ? `请先在设置中填写${missingInfo.map((field) => labels[field] || field).join('、')}` : '投递时会自动使用设置中保存的用户信息。' }} <a href="/settings/">编辑用户信息 ↗</a></p>
              <label v-for="field in extraFields" :key="field">{{ labels[field] || field }}
                <input v-model="extraContact[field]" type="text" required />
              </label>
              <el-button type="primary" native-type="submit" :loading="applying" :disabled="taskBusy || selectedRoleApplied">{{ applying ? '正在启动…' : '开始自动投递' }}</el-button>
            </form>
            <p v-if="selectedJob.can_apply" class="jobs-note">开始后会打开本机浏览器，自动填写可识别的资料字段。无法识别的字段和文件上传会暂停，请在浏览器处理后点继续。</p>
            <p v-if="result" class="apply-result" :class="result.type" role="status">{{ result.text }}</p>
        </div>
      </div>
    </div>
  </section>
</template>
