# 部署形态：后端镜像（仅 uvicorn，前端产物由 nginx 容器托管）
# 状态：本机已实测（Docker Desktop 29.9.3 / compose v5.7.1，2026-11-27）
#       2026-11-28：改为非 root 运行 + compose healthcheck（见文件末尾与 docker-compose.yml）
#       2026-12-26：E2 层序调整，浏览器安装层移到 COPY app 之前（保持 USER app 安装，不双份浏览器）
# 用法：docker build -f deploy/Dockerfile -t ai-bid-agent .
# 安全：config/secrets.yaml 由根目录 .dockerignore 排除，绝不烤进镜像；
#       运行时由 compose 以只读卷挂入，或改用环境变量 BIDAGENT_SMTP_* 注入。

FROM python:3.12-slim

WORKDIR /srv/bidagent

# 先装依赖再拷代码，利用层缓存：代码改动不触发重装
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# playwright 引擎的浏览器（ccgp 等反爬站点用）。
# 坑位一：1.65 的驱动 node 启动就要 libatomic.so.1，而 --with-deps 是先跑驱动再装依赖，
#         所以 libatomic1 必须提前手动装；
# 坑位二：1.49 旧版的 --with-deps 依赖清单引用了 Debian 已改名的字体包（ttf-unifont），故锁 1.65.2；
# 坑位三：官方 CDN（azureedge）境内构建时常 TLS 断连，切 npmmirror 二进制镜像
ENV PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright
# 坑位四：浏览器默认装在执行安装的用户家目录（/root/.cache）。下面要切到非 root 用户，
#         装在那里就找不到了——指定到系统级路径，官方 Playwright 镜像用的也是它
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# 坑位五：浏览器二进制在 USER app 之后装进预先建好的空目录 /ms-playwright（属主已是 app），
#         既不事后 chown 把 ~1GB 浏览器复制一遍（v1.4.0 曾因此 2.1GB → 3.14GB），
#         又让浏览器安装层位于 COPY app 之前——改业务代码只重打 COPY 代码薄层，
#         不再触发重下约 125MB Chromium（E2）。
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*
RUN python -m playwright install-deps chromium

# 非 root 运行：进程被攻破时拿不到 root，也写不了系统目录。
# uid/gid 固定 1000（不是系统号段里的 100/999）：Linux 主机上绑定挂载的 data/、output/
# 多半属于首个普通用户（uid 1000），对上号才写得进去；Docker Desktop（Windows/macOS）下挂载目录对任意用户可写，不受影响。
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /srv/bidagent/data /srv/bidagent/output /ms-playwright \
    && chown -R app:app /srv/bidagent /ms-playwright
USER app
# Chromium 要有一个可写的 HOME 放临时配置；USER 指令不会改这个环境变量
ENV HOME=/home/app
# 浏览器二进制以 app 身份安装（CDN 境内断连切 npmmirror，见坑位三）。
# 放在 COPY app/config 之前：这一层只依赖依赖清单与系统层，改业务代码时命中缓存（CACHED）。
RUN python -m playwright install chromium

# 应用代码放在浏览器层之后拷贝；--chown 直接写进本层元数据，不产生额外复制层
COPY --chown=app:app app ./app
COPY --chown=app:app config ./config

EXPOSE 8000

# data/ 与 output/ 由应用启动时自动创建；要持久化请在 compose 里挂卷
# （Linux 主机挂载后若报 Permission denied：chown -R 1000:1000 data output）
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
