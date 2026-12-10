# 招聘站点配置

将 `examples/job_site.example.json` 复制到本目录并按目标招聘网站修改，文件名以 `.json` 结尾。`hosts` 必须是投递页面实际域名；`submit_selector`、`success_selector` 应来自目标页面，需要上传文件的网站还可配置 `file_selector`。`fields` 的键是表单选择器，值是用户资料字段名或 `role`。

`fields` 也可使用设置页保存的身份证号、学历和教育经历字段名；字段名见 `src/openhaven/candidate_info.py`。岗位通过页面列表选择时，设置 `role_selector` 为岗位列表容器选择器；投递链接已精确对应一个岗位时，可设置 `"job_specific_link": true`。配置会在每次读取岗位时重新加载，匹配的岗位在网页显示“可自动投递”。
