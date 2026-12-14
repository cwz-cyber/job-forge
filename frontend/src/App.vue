<script setup>
import {
  ArrowRight,
  ChatLineSquare,
  CircleCheck,
  Collection,
  DataAnalysis,
  Document,
  EditPen,
  List,
  Lock,
  Search,
} from '@element-plus/icons-vue'
import JobApply from './JobApply.vue'
import PendingTasks from './PendingTasks.vue'
import Settings from './Settings.vue'

const isJobsPage = window.location.pathname.startsWith('/jobs')
const isSettingsPage = window.location.pathname.startsWith('/settings')
const isPendingPage = window.location.pathname.startsWith('/pending')
const isWorkspacePage = isJobsPage || isSettingsPage || isPendingPage

const workflows = [
  {
    number: '01',
    title: 'JD 解析',
    description: '从岗位描述中梳理要求、关键词与匹配点，让准备更有方向。',
    icon: Search,
    tone: 'blue',
  },
  {
    number: '02',
    title: '网申作答',
    description: '围绕真实经历组织回答，同时关注题目要求与字数限制。',
    icon: EditPen,
    tone: 'violet',
  },
  {
    number: '03',
    title: '简历定制',
    description: '根据目标岗位调整表达重点，让每条经历都能回溯来源。',
    icon: Document,
    tone: 'teal',
  },
  {
    number: '04',
    title: '面试材料',
    description: '准备自我介绍、常见问题与反问清单，表达更从容。',
    icon: ChatLineSquare,
    tone: 'orange',
  },
  {
    number: '05',
    title: '投递台账',
    description: '记录申请进展与状态，及时掌握每个机会的下一步。',
    icon: DataAnalysis,
    tone: 'pink',
  },
  {
    number: '06',
    title: '求职信',
    description: '结合岗位需求与个人素材，写出清楚、可信的求职表达。',
    icon: Collection,
    tone: 'indigo',
  },
]

const steps = [
  { number: '01', title: '提供真实素材', detail: '整理经历、岗位描述或题目，作为写作依据。' },
  { number: '02', title: '生成有来源的草稿', detail: '按场景组织表达，并检查引用、数字与字数。' },
  { number: '03', title: '人工核对后使用', detail: '逐段确认内容，再自行复制和提交。' },
]
</script>

<template>
  <div class="site-shell">
    <header v-if="!isWorkspacePage" class="site-header">
      <div class="container header-inner">
        <a class="brand" href="/" aria-label="OpenHaven 首页">
          <span class="brand-mark" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
          <span>OpenHaven</span>
        </a>
        <nav class="main-nav" aria-label="主导航">
          <a href="/jobs/">岗位投递</a>
          <a href="/settings/">设置</a>
          <a href="/#workflows">功能场景</a>
          <a href="/#process">工作方式</a>
          <a href="/#start">开始体验</a>
        </nav>
        <el-button class="header-action" type="primary" round tag="a" :href="isJobsPage ? '/' : '/jobs/'">
          {{ isJobsPage ? '返回首页' : '查看岗位' }} <el-icon class="button-arrow"><ArrowRight /></el-icon>
        </el-button>
      </div>
    </header>

    <main id="top" :class="{ 'workspace-main': isWorkspacePage }">
      <JobApply v-if="isJobsPage" />
      <PendingTasks v-else-if="isPendingPage" />
      <Settings v-else-if="isSettingsPage" />
      <template v-else>
      <section class="hero-section">
        <div class="hero-glow hero-glow-one"></div>
        <div class="hero-glow hero-glow-two"></div>
        <div class="container hero-grid">
          <div class="hero-copy">
            <div class="eyebrow"><span class="eyebrow-dot"></span> 为认真求职的你，准备每一次表达</div>
            <h1>让每份求职材料<br /><span>都有据可依。</span></h1>
            <p class="hero-description">从岗位分析到面试准备，OpenHaven 帮你把真实经历整理成清楚、有重点的表达。每份草稿都由你亲自核对，决定如何使用。</p>
            <div class="hero-actions">
              <el-button type="primary" size="large" round tag="a" href="/jobs/">
                查看岗位 <el-icon class="button-arrow"><ArrowRight /></el-icon>
              </el-button>
              <a class="text-link" href="#process">了解工作方式 <el-icon><ArrowRight /></el-icon></a>
            </div>
            <div class="hero-note"><el-icon><CircleCheck /></el-icon> 基于你提供的素材 <span class="note-divider"></span> 由你完成最终确认</div>
          </div>

          <div class="preview-wrap" aria-label="工作台界面示意">
            <div class="preview-orbit orbit-one"></div>
            <div class="preview-orbit orbit-two"></div>
            <div class="preview-card">
              <div class="preview-topbar">
                <span class="preview-top-logo"><span class="tiny-mark">✦</span> OpenHaven <span class="preview-top-muted">/ 工作台示意</span></span>
                <span class="window-dots"><i></i><i></i><i></i></span>
              </div>
              <div class="preview-body">
                <div class="preview-sidebar">
                  <div class="sidebar-caption">工作空间</div>
                  <div class="sidebar-item active"><el-icon><Search /></el-icon> JD 解析</div>
                  <div class="sidebar-item"><el-icon><EditPen /></el-icon> 网申作答</div>
                  <div class="sidebar-item"><el-icon><Document /></el-icon> 简历定制</div>
                  <div class="sidebar-item"><el-icon><List /></el-icon> 投递台账</div>
                  <div class="sidebar-bottom"><el-icon><Lock /></el-icon> 人工核对后使用</div>
                </div>
                <div class="preview-content">
                  <div class="preview-content-head"><span>JD 解析</span><span class="preview-draft">内容示意</span></div>
                  <p class="preview-subtitle">梳理岗位要求，找到准备方向</p>
                  <div class="preview-input"><div class="input-label">岗位描述</div><span class="skeleton-line long"></span><span class="skeleton-line medium"></span><span class="skeleton-line short"></span></div>
                  <div class="preview-result">
                    <div class="result-header"><span class="result-spark">✦</span> 分析结果 <span class="result-status">草稿待核对</span></div>
                    <div class="result-row"><span class="result-dot"></span><span>梳理岗位的核心要求与关键词</span></div>
                    <div class="result-row"><span class="result-dot"></span><span>对照已有素材，找到可强调的经历</span></div>
                    <div class="result-row"><span class="result-dot"></span><span>标记需要进一步核实的内容</span></div>
                  </div>
                </div>
              </div>
            </div>
            <div class="floating-proof"><span class="proof-icon"><el-icon><CircleCheck /></el-icon></span><span><strong>每段表达</strong><small>都从真实素材出发</small></span></div>
          </div>
        </div>
      </section>

      <section class="principles-strip" aria-label="产品原则">
        <div class="container principles-inner">
          <span class="principle-label">把握每一步</span>
          <span><el-icon><Collection /></el-icon> 素材有来源</span>
          <span><el-icon><CircleCheck /></el-icon> 草稿可核对</span>
          <span><el-icon><Lock /></el-icon> 提交由你决定</span>
        </div>
      </section>

      <section id="workflows" class="workflows-section section-pad">
        <div class="container">
          <div class="section-heading">
            <div><div class="section-kicker">WHAT YOU CAN DO</div><h2>一站整理求职路上的<br /><span>每一次重要表达</span></h2></div>
            <p>从读懂岗位，到写好材料、准备面试，六类工作流覆盖常见求职场景。</p>
          </div>
          <div class="workflow-grid">
            <article v-for="workflow in workflows" :key="workflow.number" class="workflow-card" :class="`tone-${workflow.tone}`">
              <div class="card-top"><span class="card-icon"><el-icon :size="23"><component :is="workflow.icon" /></el-icon></span><span class="card-number">{{ workflow.number }}</span></div>
              <h3>{{ workflow.title }}</h3>
              <p>{{ workflow.description }}</p>
              <span class="card-footer">真实素材 · 人工终审 <el-icon><ArrowRight /></el-icon></span>
            </article>
          </div>
        </div>
      </section>

      <section id="process" class="process-section section-pad">
        <div class="container process-layout">
          <div class="process-intro"><div class="section-kicker">HOW IT WORKS</div><h2>好表达，<br />从真实经历开始。</h2><p>工具负责整理和提示，你始终掌握内容的最后决定权。</p><el-tag effect="plain" round>清楚 · 可信 · 可核对</el-tag></div>
          <div class="steps-list"><div v-for="step in steps" :key="step.number" class="step-item"><span class="step-number">{{ step.number }}</span><div><h3>{{ step.title }}</h3><p>{{ step.detail }}</p></div><el-icon><ArrowRight /></el-icon></div></div>
        </div>
      </section>

      <section id="start" class="start-section">
        <div class="container start-inner">
          <div><div class="section-kicker">GET STARTED</div><h2>从一个岗位描述开始。</h2><p>岗位投递请进入独立页面。材料生成工作流仍通过本地命令行体验。</p></div>
          <div class="start-command"><span>本地预览请求包</span><code>PYTHONPATH=src python3 -m openhaven --profile data/candidate_profile.example.json --request examples/jd_analysis.json --dry-run</code></div>
        </div>
      </section>
      </template>
    </main>

    <footer v-if="!isWorkspacePage" class="site-footer"><div class="container footer-inner"><a class="brand" href="/"><span class="brand-mark" aria-hidden="true"><span></span><span></span><span></span><span></span></span><span>OpenHaven</span></a><span>让每份表达都有据可依。</span><a href="#top">返回顶部 ↑</a></div></footer>
  </div>
</template>
