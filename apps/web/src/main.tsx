import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './app/App'
import './styles/tokens.css'
import './styles/global.css'
// 外壳样式放在最后：它只作用于 agent-* 命名空间，不覆盖各功能页的既有样式。
import './styles/shell.css'
// 证据浏览器重排后的样式，命名空间 ev-*，同样不覆盖其他页面。
import './styles/evidence.css'
// 收尾层：品牌标记、键盘焦点、禁用态与窄屏布局。放最后才能覆盖前面的规则。
import './styles/polish.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
