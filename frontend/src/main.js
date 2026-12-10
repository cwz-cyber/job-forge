import { createApp } from 'vue'
import { ElButton, ElDialog, ElIcon, ElTag } from 'element-plus'
import 'element-plus/es/components/button/style/css'
import 'element-plus/es/components/dialog/style/css'
import 'element-plus/es/components/icon/style/css'
import 'element-plus/es/components/tag/style/css'
import './style.css'
import App from './App.vue'

createApp(App)
  .component(ElButton.name, ElButton)
  .component(ElDialog.name, ElDialog)
  .component(ElIcon.name, ElIcon)
  .component(ElTag.name, ElTag)
  .mount('#app')
