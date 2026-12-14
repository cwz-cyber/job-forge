<script setup>
import { onMounted, ref } from 'vue'
import { Bell, House, List, Setting } from '@element-plus/icons-vue'

const endpoint = ref('')
const model = ref('')
const apiKey = ref('')
const hasApiKey = ref(false)
const saving = ref(false)
const error = ref('')
const message = ref('')
const candidateInfo = ref({
  name: '', phone: '', email: '', id_number: '', gender: '', birth_month: '',
  ethnicity: '', native_place: '', exam_origin: '', political_status: '', highest_education: '',
  undergraduate_school: '', masters_school: '', doctorate_school: '',
  undergraduate_major: '', undergraduate_major_code: '',
  masters_major: '', masters_major_code: '',
  doctorate_major: '', doctorate_major_code: '', highest_education_period: '',
})
const profileSaving = ref(false)
const profileError = ref('')
const profileMessage = ref('')
const careerPlan = ref({ filename: '', preview: '', characters: 0 })
const careerPlanBusy = ref(false)

function setProfile(data) {
  const { career_plan_filename, career_plan_text, ...basic } = data
  candidateInfo.value = { ...candidateInfo.value, ...basic }
  careerPlan.value = {
    filename: career_plan_filename || '',
    preview: (career_plan_text || '').slice(0, 300),
    characters: (career_plan_text || '').length,
  }
}

onMounted(async () => {
  try {
    const response = await fetch('/api/model-settings')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '模型设置读取失败')
    endpoint.value = data.endpoint
    model.value = data.model
    hasApiKey.value = data.has_api_key
  } catch (cause) {
    error.value = cause.message || '模型设置读取失败'
  }
  try {
    const response = await fetch('/api/candidate-info')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '用户信息读取失败')
    setProfile(data)
  } catch (cause) {
    profileError.value = cause.message || '用户信息读取失败'
  }
})

async function saveProfile() {
  profileError.value = ''
  profileMessage.value = ''
  profileSaving.value = true
  try {
    const response = await fetch('/api/candidate-info', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(candidateInfo.value),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '用户信息保存失败')
    setProfile(data)
    profileMessage.value = '已保存，自动投递时会使用这些信息。'
  } catch (cause) {
    profileError.value = cause.message || '用户信息保存失败'
  } finally {
    profileSaving.value = false
  }
}

async function uploadCareerPlan(event) {
  const file = event.target.files?.[0]
  if (!file) return
  profileError.value = ''
  profileMessage.value = ''
  careerPlanBusy.value = true
  try {
    const response = await fetch('/api/candidate-info/career-plan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(file.name) },
      body: file,
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '职业规划上传失败')
    careerPlan.value = data
    profileMessage.value = '职业规划已保存，后续选择具体岗位时会使用。'
  } catch (cause) {
    profileError.value = cause.message || '职业规划上传失败'
  } finally {
    careerPlanBusy.value = false
    event.target.value = ''
  }
}

async function removeCareerPlan() {
  profileError.value = ''
  profileMessage.value = ''
  careerPlanBusy.value = true
  try {
    const response = await fetch('/api/candidate-info/career-plan', { method: 'DELETE' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '删除失败')
    careerPlan.value = { filename: '', preview: '', characters: 0 }
    profileMessage.value = '职业规划已删除。'
  } catch (cause) {
    profileError.value = cause.message || '删除失败'
  } finally {
    careerPlanBusy.value = false
  }
}

async function save() {
  error.value = ''
  message.value = ''
  saving.value = true
  try {
    const response = await fetch('/api/model-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint: endpoint.value.trim(), model: model.value.trim(), api_key: apiKey.value.trim() }),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '模型设置保存失败')
    endpoint.value = data.endpoint
    model.value = data.model
    hasApiKey.value = data.has_api_key
    apiKey.value = ''
    message.value = '已保存，后续文章解析任务会使用此模型。'
  } catch (cause) {
    error.value = cause.message || '模型设置保存失败'
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <section class="settings-workspace">
    <aside class="jobs-sidebar" aria-label="工作台导航">
      <a class="brand jobs-brand" href="/" aria-label="OpenHaven 首页">
        <span class="brand-mark" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
        <span>OpenHaven</span>
      </a>
      <p class="jobs-sidebar-caption">工作空间</p>
      <nav class="jobs-side-nav" aria-label="页面导航">
        <a href="/"><el-icon><House /></el-icon><span>首页</span></a>
        <a href="/jobs/"><el-icon><List /></el-icon><span>岗位投递</span></a>
        <a href="/pending/"><el-icon><Bell /></el-icon><span>待用户操作</span></a>
        <a href="/settings/" class="active" aria-current="page"><el-icon><Setting /></el-icon><span>设置</span></a>
      </nav>
    </aside>

    <div class="settings-content">
      <div class="settings-heading"><span class="jobs-overline">WORKSPACE SETTINGS</span><h1>设置</h1></div>
      <div class="settings-body">
        <div class="settings-intro"><h2>用户基本信息</h2><p>保存后，自动投递会读取这些资料。意向培养方向不保存。</p></div>
        <form class="settings-form" @submit.prevent="saveProfile">
          <h3>身份与联系</h3>
          <label>姓名<input v-model="candidateInfo.name" autocomplete="name" maxlength="100" required /></label>
          <label>联系方式<input v-model="candidateInfo.phone" type="tel" autocomplete="tel" maxlength="32" required /></label>
          <label>邮箱<input v-model="candidateInfo.email" type="email" autocomplete="email" maxlength="254" required /></label>
          <label>身份证号<input v-model="candidateInfo.id_number" autocomplete="off" maxlength="32" /></label>
          <label>性别<select v-model="candidateInfo.gender"><option value="">请选择</option><option>男</option><option>女</option></select></label>
          <label>出生年月<input v-model="candidateInfo.birth_month" type="month" /></label>
          <label>民族<input v-model="candidateInfo.ethnicity" maxlength="40" /></label>
          <label>籍贯<input v-model="candidateInfo.native_place" maxlength="100" placeholder="例如：浙江杭州" /></label>
          <label>生源地（高考所在省市）<input v-model="candidateInfo.exam_origin" maxlength="100" placeholder="例如：山东省济南市" /></label>
          <label>政治面貌<select v-model="candidateInfo.political_status"><option value="">请选择</option><option>中共党员</option><option>中共预备党员</option><option>共青团员</option><option>群众</option><option>民主党派</option><option>无党派</option></select></label>
          <label>最高学历学位<select v-model="candidateInfo.highest_education"><option value="">请选择</option><option>本科</option><option>硕士研究生</option><option>博士研究生</option></select></label>
          <h3>高等学习教育经历</h3>
          <label>本科毕业学校（全日制）<input v-model="candidateInfo.undergraduate_school" maxlength="150" /></label>
          <label>硕士毕业学校（全日制）<input v-model="candidateInfo.masters_school" maxlength="150" /></label>
          <label>博士毕业学校（全日制）<input v-model="candidateInfo.doctorate_school" maxlength="150" /></label>
          <h3>学习专业与代码</h3>
          <label>本科就读专业<input v-model="candidateInfo.undergraduate_major" maxlength="150" /></label>
          <label>本科专业代码<input v-model="candidateInfo.undergraduate_major_code" maxlength="32" /></label>
          <label>硕士就读专业<input v-model="candidateInfo.masters_major" maxlength="150" /></label>
          <label>硕士专业代码<input v-model="candidateInfo.masters_major_code" maxlength="32" /></label>
          <label>博士就读专业<input v-model="candidateInfo.doctorate_major" maxlength="150" /></label>
          <label>博士专业代码<input v-model="candidateInfo.doctorate_major_code" maxlength="32" /></label>
          <label>最高学历起止时间<input v-model="candidateInfo.highest_education_period" maxlength="40" placeholder="例如：2022.09–2025.06" /></label>
          <el-button type="primary" native-type="submit" :loading="profileSaving">保存用户信息</el-button>
        </form>
        <div class="settings-form career-plan-profile">
          <h3>职业规划文件</h3>
          <p class="settings-hint">用于从招聘网站的具体岗位中选择更合适的一项。支持 TXT、MD、DOCX、PDF，文件中的文字会加密保存。</p>
          <input type="file" accept=".txt,.md,.docx,.pdf" :disabled="careerPlanBusy" aria-label="上传职业规划文件" @change="uploadCareerPlan" />
          <p v-if="careerPlan.filename">已导入：{{ careerPlan.filename }}（{{ careerPlan.characters }} 字）</p>
          <p v-if="careerPlan.preview" class="settings-hint">内容预览：{{ careerPlan.preview }}</p>
          <el-button v-if="careerPlan.filename" :disabled="careerPlanBusy" @click="removeCareerPlan">删除职业规划</el-button>
        </div>
        <p class="settings-hint">资料绑定当前本机系统账号并加密存储；加密密钥和本机用户标识请妥善备份。</p>
        <p v-if="profileMessage" class="apply-result success" role="status">{{ profileMessage }}</p>
        <p v-if="profileError" class="jobs-error" role="alert">{{ profileError }}</p>
        <div class="settings-divider"></div>
        <div class="settings-intro"><h2>解析模型</h2><p>所有后续公众号文章的投递流程解析共用此配置。</p></div>
        <form class="settings-form" @submit.prevent="save">
          <label>HTTPS 接口地址<input v-model="endpoint" type="url" required placeholder="https://…/v1/chat/completions" /></label>
          <label>模型名称<input v-model="model" required placeholder="gpt-6.1-sol" /></label>
          <label>API Key <small>{{ hasApiKey ? '已配置，留空保持现有密钥' : '尚未配置' }}</small><input v-model="apiKey" type="password" autocomplete="new-password" :placeholder="hasApiKey ? '留空保持现有密钥' : '填写模型接口密钥'" /></label>
          <el-button type="primary" native-type="submit" :loading="saving">保存设置</el-button>
        </form>
        <p class="settings-hint">配置保存在本机服务端；页面不会显示已保存的密钥。</p>
        <p v-if="message" class="apply-result success" role="status">{{ message }}</p>
        <p v-if="error" class="jobs-error" role="alert">{{ error }}</p>
      </div>
    </div>
  </section>
</template>
