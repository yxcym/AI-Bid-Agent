import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// base='./'：构建产物用相对路径引用，任何子路径/反代下都能直接服务
// server.proxy：npm run dev 时把 /api 转给后端 8000，前后端各自热更新
// manualChunks：按需引入后三图 + echarts/core 本身就有 565KB（gzip ~193KB），
// 若把 zrender 和 echarts 打在一个文件里就会触发默认 500KB 单 chunk 告警。
// 按渲染引擎（zrender）与图表库（echarts）的物理边界拆成两个并行加载的 chunk，
// 两个都 <500KB，且 zrender 比 echarts 更稳定、缓存命中率更高；刻意不调 chunkSizeWarningLimit 掩盖告警。
const groupEcharts = (id: string): string | undefined => {
  const p = id.replace(/\\/g, '/')
  if (p.includes('/node_modules/zrender/')) return 'zrender'
  if (p.includes('/node_modules/echarts/')) return 'echarts'
  return undefined
}

export default defineConfig({
  plugins: [vue()],
  base: './',
  build: {
    rollupOptions: {
      output: {
        manualChunks: groupEcharts,
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
