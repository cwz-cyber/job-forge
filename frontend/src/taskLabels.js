export const loginPrompts = {
  login: '等待登录招聘网站',
  wechat_login: '等待微信扫码登录',
}

export function resumeLabel(step) {
  if (step === 'site_check') return '已核对网站，继续自动投递'
  if (step === 'resume_save') return '已核对简历，继续自动投递'
  if (step === 'login') return '我已登录，继续自动投递'
  if (step === 'recovery_check') return '已确认未投递，继续自动投递'
  return '我已完成，继续自动投递'
}
