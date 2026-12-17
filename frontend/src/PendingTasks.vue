<script setup>
import { loginPrompts, resumeLabel } from './taskLabels.js'
import { onMounted, onUnmounted, ref } from 'vue'
import { Bell, House, List, Setting } from '@element-plus/icons-vue'

const pending = ref([])
const loading = ref(true)
const busyId = ref('')
const error = ref('')
let refreshTimer

async function loadPending() {
  try {
    const response = await fetch('/api/applications/active')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '任务读取失败')
    pending.value = (data.tasks || []).filter((task) => task.status === 'waiting_user')
    error.value = ''
  } catch (cause) {
    error.value = cause.message || '任务读取失败'
  } finally {
    loading.value = false
  }
}

async function taskAction(task, action) {
  busyId.value = task.task_id
  error.value = ''
  try {
    const response = await fetch(`/api/applications/${task.task_id}/${action}`, {
      method: 'POST',
      headers: task.recovery_id ? { 'X-Recovery-Id': task.recovery_id } : {},
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '操作失败')
    pending.value = pending.value.filter((item) => item.task_id !== task.task_id)
    await loadPending()
  } catch (cause) {
    error.value = cause.message || '操作失败'
  } finally {
    busyId.value = ''
  }
}

async function markSubmitted(task) {
  busyId.value = task.task_id
  error.value = ''
  try {
    const response = await fetch('/api/applications/mark-submitted', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        record_id: task.record_id, role: task.role,
        task_id: task.task_id, recovery_id: task.recovery_id,
      }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '状态保存失败')
    pending.value = pending.value.filter((item) => item.task_id !== task.task_id)
    await loadPending()
  } catch (cause) {
    error.value = cause.message || '状态保存失败'
  } finally {
    busyId.value = ''
  }
}

function jobHref(task) {
  return `/jobs/?${new URLSearchParams({ keyword: task.company, record_id: task.record_id })}`
}

onMounted(() => {
  loadPending()
  refreshTimer = setInterval(loadPending, 3000)
})
onUnmounted(() => clearInterval(refreshTimer))
</script>

<template>
  <section class="pending-workspace">
    <aside class="jobs-sidebar" aria-label="工作台导航">
      <a class="brand jobs-brand" href="/" aria-label="OpenHaven 首页">
        <span class="brand-mark" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
        <span>OpenHaven</span>
      </a>
      <p class="jobs-sidebar-caption">工作空间</p>
      <nav class="jobs-side-nav" aria-label="页面导航">
        <a href="/"><el-icon><House /></el-icon><span>首页</span></a>
        <a href="/jobs/"><el-icon><List /></el-icon><span>岗位投递</span></a>
        <a href="/pending/" class="active" aria-current="page"><el-icon><Bell /></el-icon><span>待用户操作</span></a>
        <a href="/settings/"><el-icon><Setting /></el-icon><span>设置</span></a>
      </nav>
    </aside>

    <div class="pending-content">
      <div class="settings-heading"><span class="jobs-overline">ACTION REQUIRED</span><h1>待用户操作</h1></div>
      <div class="pending-body">
        <p class="pending-intro">以下投递任务需要你在招聘网站完成操作或确认结果。</p>
        <p v-if="error" class="jobs-error" role="alert">{{ error }}</p>
        <p v-if="loading" class="jobs-note">正在读取任务…</p>
        <p v-else-if="!pending.length && !error" class="pending-empty">当前没有待处理的投递任务。</p>
        <article v-for="task in pending" :key="task.task_id" class="pending-card">
          <div class="pending-card-heading"><div><strong>{{ task.company }}</strong><span>{{ task.opened_role || task.role }}</span></div><span class="pending-badge">{{ task.wait_title || loginPrompts[task.current_step] || '待用户操作' }}</span></div>
          <p>{{ task.message }}</p>
          <div class="pending-card-actions">
            <span v-if="task.auto_resume" class="jobs-note" role="status">正在检测，完成后自动继续</span>
            <el-button v-if="!['document_link', 'wechat_login'].includes(task.current_step)" :type="task.auto_resume ? 'default' : 'primary'" :loading="busyId === task.task_id" :disabled="!!busyId" @click="taskAction(task, 'resume')">{{ resumeLabel(task.current_step) }}</el-button>
            <el-button v-if="task.current_step === 'recovery_check'" :disabled="!!busyId" @click="markSubmitted(task)">已提交，记录结果</el-button>
            <el-button :disabled="!!busyId" @click="taskAction(task, 'cancel')">取消任务</el-button>
            <a :href="jobHref(task)">查看岗位详情 →</a>
          </div>
        </article>
      </div>
    </div>
  </section>
</template>
