"""投递暂停时只读取页面状态，后续操作由原投递流程复核。"""
from urllib.parse import urlparse


# 提示标题、检测成功后的进度消息
WAIT_STEPS = {
    "login": ("等待登录招聘网站", "已检测到登录成功"),
    "wechat_login": ("等待微信扫码登录", "已检测到登录成功"),
    "verification": ("等待完成网站验证", "已检测到投递页面"),
    "article": ("等待打开招聘公告", "已检测到公告正文"),
    "job_list": ("等待打开岗位列表", "已检测到岗位列表"),
    "job_detail": ("等待打开目标岗位", "已检测到目标岗位"),
    "select_role": ("等待选择岗位", "已检测到岗位选择"),
    "select_company": ("等待选择招聘单位", "已检测到招聘单位"),
    "open_form": ("等待打开报名表", "已检测到报名表"),
    "resume_section": ("等待打开简历页签", "已检测到简历编辑区"),
    "resume_fields": ("等待补充简历资料", "简历必填项已补齐"),
    "resume_save": ("等待核对简历保存结果", "已检测到简历记录"),
    "form_fields": ("等待补充报名资料", "报名资料已补齐"),
    "declaration": ("等待本人确认声明", "已检测到声明确认"),
    "upload": ("等待上传附件", "已检测到附件上传完成"),
    "site_check": ("等待确认招聘网站", ""),
    "document_link": ("等待提供登记表链接", ""),
}


def wait_for_user(task, page, step, message, ready, *, navigate=False):
    url = page.url

    def check():
        from playwright.sync_api import Error as PlaywrightError

        if page.is_closed():
            raise ValueError("招聘窗口已关闭，无法继续检测，请重新打开投递任务")
        try:
            # 同步 Playwright 需要让出执行权才能收到导航事件。
            page.wait_for_timeout(1)
            if page.url != url and (not navigate or urlparse(page.url)[:2] != urlparse(url)[:2]):
                return False
            observed = page.url
            return bool(ready()) and page.url == observed
        except PlaywrightError:
            # 页面跳转或控件重建时，等待下一轮观察。
            return False

    task.pause(message + "检测完成后会自动继续，请勿手动提交申请。", step=step, resume_when=check)


def settled_fields(scope, valid):
    """连续观察到同一组有效值，避免用户刚输入第一个字就保存。"""
    last = None

    def check():
        nonlocal last
        if not valid():
            last = None
            return False
        fields = scope.locator("input:visible,textarea:visible,select:visible").evaluate_all("""els =>
            els.filter(el => !el.disabled && !['button','submit','reset','password'].includes(el.type))
               .map(el => [el.id, el.name, el.type, el.type === 'file' ? el.files.length : el.value,
                           el.checked, el.validity.valid, el.getAttribute('aria-invalid')])""")
        if not fields or any(not item[-2] or item[-1] == "true" for item in fields if item[2] != "file"):
            last = None
            return False
        stable = fields == last
        last = fields
        return stable

    return check
