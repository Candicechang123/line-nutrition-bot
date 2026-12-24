# LINE 群組營養機器人

群組裡 @機器人 + 文字或傳餐點照片，算營養比例（著重蛋白質），並依 InBody 資料給當日缺乏/補充建議。

## 功能
- 文字估算：`@機器人 雞胸1份 白飯1碗 雞蛋2顆`（內建食物表；設定 OPENAI_API_KEY 後改用 AI 估算，更準）
- 照片估算：傳餐點照片（需 OPENAI_API_KEY 做影像辨識；沒設定會請使用者補文字）
- InBody 設定：`inbody 體重70 骨骼肌32 體脂18 目標增肌`（目標可增肌/減脂/維持，蛋白質目標=體重×2.0/2.2/1.6 g）
- 每餐記錄後自動回報今日累計與還缺多少蛋白質、建議補什麼
- 查進度：`今日`；指令說明：`幫助`
- 群組只回應有 @ 機器人的文字訊息，不洗版；每位使用者資料分開存（SQLite）

## 你需要做的設定（約 10 分鐘）
1. 到 LINE Developers Console（developers.line.biz）用 LINE 帳號登入
2. 建立 Provider → 建立 Messaging API Channel（這就是你的機器人帳號，取個名字）
3. 在 Channel 設定裡：
   - 「允許加入群組」打開（Allow bot to join group chats）
   - 關閉自動回覆訊息（Auto-reply messages）
   - 取得 Channel secret 與 Channel access token（long-lived）
4. 把這支程式部署到有 HTTPS 的地方（Render / Railway / Fly.io 免費方案都可），環境變數設定：
   - `LINE_CHANNEL_SECRET`
   - `LINE_CHANNEL_ACCESS_TOKEN`
   - `OPENAI_API_KEY`（選用，照片辨識需要）
5. 把部署網址填回 LINE Console 的 Webhook URL，開啟 Use webhook，按 Verify 通過
6. 用 Channel 的 QR code 加機器人好友，邀請進群組，@它試試

## 本地測試
```bash
LINE_CHANNEL_SECRET=xxx LINE_CHANNEL_ACCESS_TOKEN=yyy python3 app.py
# 另開終端用 ngrok http 8080 取得 HTTPS 網址填 Webhook
```

## 注意
- 營養數字是估算，僅供參考，不是醫療建議
- 照片辨識每張會呼叫一次 AI API，有少量費用

## v2 新增
- Flex 營養卡片（仿截圖：餐名、kcal、蛋白質(Protein)/碳水(Carbs)/脂肪(Fat) 彩色數字、「修正這餐」「移除這餐」按鈕）
- 修改餐點：按鈕或傳「改 #編號 雞胸150g」「刪 #編號」
- 選單：傳 menu；今日食譜：傳「食譜」或日期 2026-12-24；週報：近7天
- 體重紀錄：傳「體重 70.5」；InBody 設定同前
- 建議食譜：依蛋白質缺口推薦
- 圖文選單 Rich Menu：richmenu.json 為三格（今日/食譜/選單），需在 LINE Official Account Manager 上傳一張 2500x843 選單圖並綁定，或用 Messaging API 建立
