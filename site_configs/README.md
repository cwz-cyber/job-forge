# 招聘站点配置

将 `examples/job_site.example.json` 复制到本目录并按目标招聘网站修改，文件名以 `.json` 结尾。`hosts` 必须是投递页面实际域名；`submit_selector`、`success_selector` 应来自目标页面，需要上传文件的网站还可配置 `file_selector`。`fields` 的键是表单选择器，值是用户资料字段名或 `role`。

`fields` 也可使用设置页保存的身份证号、学历和教育经历字段名；字段名见 `src/openhaven/candidate_info.py`。岗位通过页面列表选择时，设置 `role_selector` 为岗位列表容器选择器；投递链接已精确对应一个岗位时，可设置 `"job_specific_link": true`。配置会在每次读取岗位时重新加载，匹配的岗位在网页显示“可自动投递”。

使用 `role_selector` 时，原生下拉框应有唯一选中项和非空值。自定义列表应能定位唯一选中项，例如带有 `aria-selected="true"` 或 `.is-selected` 的岗位。若选岗后列表消失，表单需要有映射到 `role` 的岗位字段。系统会在上传和提交前复核岗位名称及可读取的标识。

网页自动投递时，`file_selector` 应唯一定位简历的文件输入框。异步上传时，`file_success_selector` 应定位上传成功后的单个文件条目。条目需包含完整文件名和稳定的附件标识，例如 `data-file-id`、`data-attachment-id`、指向该文件的下载链接或 `data-sha256`。只有文件名、标识变化或出现多个附件时，系统会停止提交。

可用 `job_description_selector` 指定当前岗位的职责和要求容器。页面未提供岗位要求时，系统会读取该岗位已保存的描述。
