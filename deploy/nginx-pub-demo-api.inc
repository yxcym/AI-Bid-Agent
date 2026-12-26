# 公网演示共享 location 片段（被 server 块 include，挂载在 /etc/nginx/pub-demo-api.inc）
# 原则：默认拒绝（default deny）。只放行下列显式列出的方法与路径，其余 /api/ 一律在 nginx 边缘 403，
# 即使将来后端新增了未做 _forbid_demo 的新写接口，公网边缘也默认进不去。
# 注意：正则 location 的匹配优先级高于前缀 location /api/，因此精确路径用 =，数字 ID 路径用受限正则，
# /export 等后缀不会匹配受限正则，最终落入底部 location /api/ 兜底 403。

# 后端存活与版本（前端首屏检测）
location = /api/health {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 流程轨道真实进度轮询（只读内存快照）
location = /api/pipeline/progress {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 演示核心：跑全链路（后端沙箱强制免推送、只写演示沙箱指纹库；此处再按 IP 限速防脚本狂刷抓取）
location = /api/pipeline/run {
    limit_except POST { deny all; }
    limit_req zone=pubdemo_run burst=3 nodelay;
    limit_req_status 429;
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 300s;
}

# 只解析意图不抓站，无副作用（单独限速防批量调用烧 LLM token）
location = /api/intent/parse {
    limit_except POST { deny all; }
    limit_req zone=pubdemo_parse burst=10 nodelay;
    limit_req_status 429;
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 120s;
}

# 订阅列表（只读；增/删/改/暂停/恢复/立即执行均不列入白名单）
location = /api/tasks {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 截止提醒只读预览（测试试发接口不在白名单）
location = /api/reminders/preview {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 运行趋势与历史回看（只读）
location = /api/history/daily {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

location = /api/history/recent {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 注意：只允许 /api/history/recent/<数字>，/api/history/recent/<id>/export 会落入兜底 403
location ~ ^/api/history/recent/[0-9]+$ {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 产物列表与 Word 下载（下载演示产物是评委体验的关键路径）
location = /api/files {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

location ~ ^/api/files/.+$ {
    limit_except GET { deny all; }
    proxy_pass http://app:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 60s;
}

# 默认拒绝：其余所有 /api/ 请求（含未列名的新接口、非 GET 修改任务、清空/补推/测试推送）一律边缘拦截
location /api/ {
    default_type application/json;
    return 403 '{"success":false,"message":"公网演示模式：该接口未对评委开放"}';
}

# 统一把 limit_except/鉴权后的 403 与限速 429 输出为 JSON，前端可直接弹出友好中文提示（401 不拦截，保留浏览器登录弹窗）
location @pub_err_403 {
    default_type application/json;
    return 403 '{"success":false,"message":"公网演示模式：该操作或接口未对评委开放"}';
}

location @pub_err_429 {
    default_type application/json;
    return 429 '{"success":false,"message":"演示请求过于频繁（已开启公网限速保护），请稍等几秒再试"}';
}

# 前端静态资源：SPA 回退 index.html；静态文件带缓存，index.html 不强缓存
location / {
    root /usr/share/nginx/html;
    index index.html;
    try_files $uri $uri/ /index.html;
}
