# 本地预览应用授权

在 `frontend/` 下运行 `VITE_MOCK_APP_ACCESS=true npm start`，打开 [本地首页](http://localhost:5173/)。也可以在 `frontend/.env.development.local` 中设置 `VITE_MOCK_APP_ACCESS=true`，再运行 `npm start`。页面上方的 `Local preview` 表明当前使用模拟数据。

- 在 [MCP 详情页](http://localhost:5173/server-edit?id=aws&isReadOnly=true) 或 [编辑页](http://localhost:5173/server-edit?id=aws) 底部打开 **My apps**。撤销 Cursor 对 AWS 的访问后，返回首页进入 GitHub，仍可看到 Cursor 的授权。
- AWS 和 GitHub 使用 OAuth。[Time](http://localhost:5173/server-edit?id=time) 默认使用 No Auth。编辑已有服务器时，只有选中 OAuth 才显示 **My apps**，切换到 No Auth 或 API Key 会立即隐藏按钮。
- 在首页左下角用户菜单中选择 **Revoke all app access**。点 **View details** 可区分同名的客户端。全部撤销后，再次打开菜单中的同一项可查看空状态。

预览会在浏览器内存中保存授权变化，刷新页面即可重置。可在页面地址中加入 `mockState` 参数后重新加载。

| 预览场景 | 交互 |
| --- | --- |
| [空列表](http://localhost:5173/server-edit?id=aws&mockState=empty) | 打开 My apps 查看无授权状态 |
| [持续加载](http://localhost:5173/server-edit?id=aws&mockState=loading) | 打开 My apps 查看骨架屏，移除参数后刷新即可恢复 |
| [读取失败](http://localhost:5173/server-edit?id=aws&mockState=error) | 第一次读取失败，点 Try again 恢复 |
| [单项撤销失败](http://localhost:5173/server-edit?id=aws&mockState=revokeError) | 首次确认撤销失败，点 Retry 重试 |
| [全部撤销中断](http://localhost:5173/?mockState=partial) | 全部撤销后剩余两个应用，点 Try again 仅重试剩余授权 |
| [仅交互式令牌](http://localhost:5173/?mockState=tokens) | 全部撤销只清除资源授权，令牌仍有效 |

开关仅在 Vite 开发模式生效。共享 HTTP 客户端会在本地处理请求，未模拟的操作会返回错误。恢复联调时，移除开关或设为 `false`，再重启开发服务。旧授权页面的 `VITE_MOCK_CONSENT_API` 开关独立生效。
