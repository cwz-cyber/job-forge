<script setup>
import { computed, h, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({ resume: { type: Object, required: true } })

const emphasis = computed(() => {
  const words = [...new Set(props.resume.matched_keywords || [])].sort((a, b) => b.length - a.length)
  if (!words.length) return null
  return new RegExp(words.map((word) => {
    const left = /^[A-Za-z0-9_]/.test(word) ? '(?<![A-Za-z0-9_])' : ''
    const right = /[A-Za-z0-9_+#]$/.test(word) ? '(?![A-Za-z0-9_])' : ''
    return left + word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + right
  }).join('|'), 'g')
})

function KeywordText({ text }) {
  if (!emphasis.value) return text
  const parts = []
  let offset = 0
  for (const match of text.matchAll(emphasis.value)) {
    parts.push(text.slice(offset, match.index), h('strong', match[0]))
    offset = match.index + match[0].length
  }
  parts.push(text.slice(offset))
  return parts
}
KeywordText.props = ['text']

const pageSpace = ref(null)
const sheet = ref(null)
const scale = ref(1)
const scaledHeight = ref(1123)
let observer

onMounted(() => {
  observer = new ResizeObserver(() => {
    scale.value = Math.min(1, pageSpace.value.clientWidth / sheet.value.offsetWidth)
    scaledHeight.value = sheet.value.offsetHeight * scale.value
  })
  observer.observe(pageSpace.value)
  observer.observe(sheet.value)
})

onBeforeUnmount(() => observer?.disconnect())

const sectionSubtitles = {
  教育背景: 'Education',
  实习经历: 'Internships',
  项目经历: 'Projects',
  项目经验: 'Projects',
  实习与项目经历: 'Internships and Projects',
  个人优势: 'Strengths',
  核心技能: 'Skill',
  开源贡献: 'Open Source Contributions',
  荣誉证书: 'Honors and Certifications',
  社团经历: 'Campus Activities',
  自我评价: 'Self-Assessment',
}
const experienceTitles = new Set(['项目经验', '项目经历', '实习经历', '实习与项目经历'])
</script>

<template>
  <div class="resume-preview-frame" tabindex="0" role="region" aria-label="简历正文">
    <div ref="pageSpace" class="resume-page-space" :style="{ height: `${scaledHeight}px` }">
      <article ref="sheet" class="resume-sheet" :style="{ transform: `scale(${scale})` }">
        <p class="resume-banner" lang="en">Personal Resume</p>
        <header class="resume-basics">
          <div class="resume-identity">
            <div class="resume-basic-details">
              <h3>{{ resume.name ? `${resume.name}的简历` : '个人简历' }}</h3>
              <p v-if="resume.phone || resume.email" class="resume-contact">
                <span v-if="resume.phone">电话：<strong>{{ resume.phone }}</strong></span>
                <span v-if="resume.email">邮箱：<strong>{{ resume.email }}</strong></span>
              </p>
              <p class="resume-direction">求职方向：<strong>{{ resume.role }}</strong></p>
              <p v-if="resume.resume_status || resume.political_status || resume.resume_website" class="resume-meta">
                <span v-if="resume.resume_status">求职状态：{{ resume.resume_status }}</span>
                <span v-if="resume.political_status">政治面貌：{{ resume.political_status }}</span>
                <span v-if="resume.resume_website">{{ resume.resume_website }}</span>
              </p>
            </div>
            <img v-if="resume.resume_photo" class="resume-photo" :src="resume.resume_photo" alt="简历照片" />
          </div>
        </header>
        <section v-for="section in resume.sections.filter(item => item.entries?.length || item.bullets?.length)"
          :key="section.title" class="resume-section" :class="{ 'resume-experience': experienceTitles.has(section.title),
            'resume-education': section.title === '教育背景' }">
          <h4><span>{{ section.title }}</span><em lang="en">{{ sectionSubtitles[section.title] }}</em></h4>
          <div v-if="section.entries">
            <article v-for="(entry, index) in section.entries" :key="index" class="resume-entry">
              <div v-if="entry.heading.length" class="resume-entry-heading">
                <strong>{{ entry.heading[0] }}</strong><span><KeywordText :text="entry.heading[1]" /></span>
                <span><KeywordText :text="entry.heading[2]" /></span>
              </div>
              <p v-for="(detail, detailIndex) in entry.details" :key="detailIndex"
                :class="{ 'resume-entry-bullet': section.title === '教育背景' || ['个人职责', '项目业绩'].includes(detail.label)
                  || (!entry.heading.length && !experienceTitles.has(section.title)) }">
                <span v-if="detail.label">{{ detail.label }}：</span><KeywordText :text="detail.text" />
              </p>
            </article>
          </div>
          <ul v-else-if="section.bullets.length">
            <li v-for="(bullet, index) in section.bullets" :key="index"><KeywordText :text="bullet" /></li>
          </ul>
        </section>
      </article>
    </div>
  </div>
</template>

<style scoped src="../../src/openhaven/resume.css"></style>

<style scoped>
.resume-preview-frame {
  max-height: 63vh;
  overflow: auto;
  padding: clamp(8px, 3vw, 24px);
  background: #f0f3f7;
  border: 1px solid #e4eaf2;
  border-radius: 8px;
}

.resume-page-space { overflow: hidden; }
.resume-sheet { transform-origin: top left; }
</style>
