<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'

defineProps({ resume: { type: Object, required: true } })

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
</script>

<template>
  <div class="resume-preview-frame" tabindex="0" role="region" aria-label="简历正文">
    <div ref="pageSpace" class="resume-page-space" :style="{ height: `${scaledHeight}px` }">
      <article ref="sheet" class="resume-sheet" :style="{ transform: `scale(${scale})` }">
        <p class="resume-banner" lang="en">Personal Resume</p>
        <header class="resume-basics">
          <div class="resume-basic-details">
            <h3>{{ resume.name ? `${resume.name}的简历` : '个人简历' }}</h3>
            <p v-if="resume.phone || resume.email" class="resume-contact">
              <span v-if="resume.phone">电话：<strong>{{ resume.phone }}</strong></span>
              <span v-if="resume.email">邮箱：<strong>{{ resume.email }}</strong></span>
            </p>
            <p class="resume-direction">求职方向：<strong>{{ resume.role }}</strong></p>
            <p v-if="resume.resume_status || resume.political_status || resume.resume_website" class="resume-meta">
              {{ [resume.resume_status && `求职状态：${resume.resume_status}`, resume.political_status && `政治面貌：${resume.political_status}`, resume.resume_website].filter(Boolean).join(' | ') }}
            </p>
          </div>
          <div v-if="resume.resume_photo" class="resume-photo">
            <img :src="resume.resume_photo" alt="简历照片" />
          </div>
        </header>
        <section v-for="section in resume.sections" :key="section.title" class="resume-section">
          <h4><span>{{ section.title }}</span><em lang="en">{{ sectionSubtitles[section.title] }}</em></h4>
          <div v-if="section.entries">
            <article v-for="(entry, index) in section.entries" :key="index" class="resume-entry">
              <div v-if="entry.heading.length" class="resume-entry-heading">
                <strong>{{ entry.heading[0] }}</strong><span>{{ entry.heading[1] }}</span><span>{{ entry.heading[2] }}</span>
              </div>
              <p v-for="(detail, detailIndex) in entry.details" :key="detailIndex"
                :class="{ 'resume-entry-bullet': detail.label || !entry.heading.length }">
                <strong v-if="detail.label">{{ detail.label }}：</strong>{{ detail.text }}
              </p>
            </article>
          </div>
          <ul v-else-if="section.bullets.length">
            <li v-for="(bullet, index) in section.bullets" :key="index">{{ bullet }}</li>
          </ul>
        </section>
      </article>
    </div>
  </div>
</template>

<style scoped>
.resume-preview-frame {
  max-height: 63vh;
  overflow: auto;
  padding: clamp(8px, 3vw, 24px);
  background: #f0f3f7;
  border: 1px solid #e4eaf2;
  border-radius: 8px;
}

.resume-sheet {
  box-sizing: border-box;
  width: 595.3pt;
  min-height: 841.9pt;
  padding: 36pt;
  transform-origin: top left;
  background: #fff;
  color: #202938;
  font: 14pt/1.4 "PingFang SC", "Microsoft YaHei", sans-serif;
  overflow-wrap: anywhere;
}

.resume-page-space { overflow: hidden; }

.resume-banner {
  display: flex;
  align-items: center;
  gap: 8pt;
  margin: 0 0 14pt;
  padding: 3pt 12pt;
  border-top: 2.5pt solid #10b981;
  background: #f4f5f6;
  color: #697280;
  text-align: center;
  font: 9pt/14pt Arial, sans-serif;
  letter-spacing: 1.7pt;
}

.resume-banner::before, .resume-banner::after {
  content: '';
  flex: 1;
  border-top: 0.5pt solid #d0d8e4;
}

.resume-sheet h3 {
  margin: 0 0 4pt;
  color: #10b981;
  font-size: 24pt;
  line-height: 30pt;
}

.resume-basics { display: flex; margin-bottom: 9pt; }
.resume-basic-details { flex: 1; min-width: 0; }
.resume-photo { flex: 0 0 84pt; display: flex; justify-content: flex-end; align-items: flex-start; }
.resume-photo img { display: block; max-width: 62pt; max-height: 90pt; }

.resume-contact {
  display: flex;
  flex-wrap: wrap;
  gap: 0 10pt;
  margin: 0 0 3pt;
}

.resume-contact, .resume-direction, .resume-meta { color: #697280; }
.resume-contact strong, .resume-direction strong { color: #202938; }
.resume-direction, .resume-meta { margin: 0 0 3pt; }
.resume-section { margin-top: 6pt; }
.resume-section h4 {
  display: flex;
  align-items: baseline;
  gap: 4pt;
  margin: 0 0 3pt;
  border-bottom: 0.5pt solid #c8eedf;
  font: bold 14pt/1.4 "PingFang SC", "Microsoft YaHei", sans-serif;
}

.resume-section h4 span { padding: 0 6pt; background: #10b981; color: #fff; }
.resume-section h4 em { color: #10b981; font: italic 9pt Arial, sans-serif; }
.resume-section ul { margin: 0; padding-left: 15pt; }
.resume-section li { margin-bottom: 3pt; white-space: pre-line; }
.resume-entry + .resume-entry { margin-top: 6pt; }
.resume-entry-heading { display: grid; grid-template-columns: 210pt 175pt 1fr; margin: 3pt 0; }
.resume-entry-heading > :last-child { text-align: right; }
.resume-entry p { margin: 0 0 3pt; white-space: pre-line; }
.resume-entry-bullet { position: relative; padding-left: 15pt; }
.resume-entry-bullet::before { content: '•'; position: absolute; left: 4pt; }
</style>
