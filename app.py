#!/usr/bin/env python3
"""LINE 群組營養機器人：@機器人 + 文字/照片 -> 營養比例（著重蛋白質）+ InBody 當日建議。
環境變數：LINE_CHANNEL_SECRET, LINE_CHANNEL_ACCESS_TOKEN
選用：OPENAI_API_KEY（照片辨識與食物估算；沒設定時用內建食物表估算文字，照片會請使用者補文字）
"""
import base64, hashlib, hmac, json, os, re, sqlite3, urllib.request
from datetime import date, datetime, timezone, timedelta
class _TWDate(date):
    @classmethod
    def today(cls): return (datetime.now(timezone.utc)+timedelta(hours=8)).date()
date=_TWDate
from http.server import BaseHTTPRequestHandler, HTTPServer

SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
OPENAI_KEY = os.environ.get("OPENAI_API_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DB = os.path.join(os.path.dirname(__file__), "bot.db")

# 常見食物每份估算 (熱量kcal, 蛋白質g, 碳水g, 脂肪g)
FOODS = {
    "雞胸": (165, 31, 0, 3.6), "雞腿": (209, 26, 0, 11), "雞蛋": (78, 6, 0.6, 5),
    "茶葉蛋": (80, 7, 1, 5), "水煮蛋": (78, 6, 0.6, 5), "牛奶": (150, 8, 12, 8),
    "豆漿": (110, 7, 8, 5), "豆腐": (90, 9, 2, 5), "牛肉": (250, 26, 0, 15),
    "豬肉": (242, 27, 0, 14), "鮭魚": (208, 20, 0, 13), "鮪魚": (132, 28, 0, 1),
    "蝦": (99, 24, 0, 0.3), "白飯": (280, 5, 62, 0.5), "糙米飯": (260, 5, 55, 2),
    "麵": (350, 12, 65, 4), "地瓜": (130, 2, 30, 0.2), "優格": (100, 10, 6, 4),
    "希臘優格": (120, 17, 6, 4), "蛋白粉": (120, 24, 3, 1), "起司": (113, 7, 1, 9),
    "毛豆": (122, 11, 9, 5), "滷肉飯": (600, 18, 75, 24), "雞肉飯": (550, 28, 70, 16),
    "便當": (750, 30, 90, 28), "沙拉": (200, 8, 15, 12), "香蕉": (105, 1, 27, 0.4),
    "燕麥": (150, 5, 27, 3), "吐司": (160, 6, 30, 2), "漢堡": (550, 25, 45, 28),
}

DATABASE_URL=os.environ.get("DATABASE_URL","")
class PG:
    """Postgres wrapper mimicking sqlite3 cursor usage; data survives redeploys."""
    def __init__(self):
        import psycopg
        self.conn=psycopg.connect(DATABASE_URL, autocommit=False)
        self.cur=self.conn.cursor(); self.lastrowid=None
    def execute(self, sql, params=()):
        q=sql.replace("?","%s").replace("user=",'"user"=').replace("(user,",'("user",').replace("user TEXT",'"user" TEXT')
        q=q.replace("INTEGER PRIMARY KEY AUTOINCREMENT","SERIAL PRIMARY KEY")
        q=q.replace("INSERT OR REPLACE INTO inbody VALUES(%s,%s)",
                    'INSERT INTO inbody("user",data) VALUES(%s,%s) ON CONFLICT("user") DO UPDATE SET data=EXCLUDED.data')
        q=q.replace("day>=date('now','-6 days')","day>=(CURRENT_DATE-INTERVAL '6 days')::text")
        if q.startswith("INSERT INTO meals"): q+=" RETURNING id"
        self.cur.execute(q, params)
        if "RETURNING id" in q: self.lastrowid=self.cur.fetchone()[0]
        return self
    def fetchone(self): return self.cur.fetchone()
    def fetchall(self): return self.cur.fetchall()
    def commit(self): self.conn.commit()
    def close(self): self.conn.close()

def db():
    c = PG() if DATABASE_URL else sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS inbody(user TEXT PRIMARY KEY, data TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS meals(id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, day TEXT, kcal REAL, p REAL, c REAL, f REAL, note TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS exercise(id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, day TEXT, kind TEXT, minutes REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS weights(user TEXT, day TEXT, weight REAL, muscle REAL, fat_pct REAL)")
    c.commit()
    return c

def protein_target(ib):
    w = ib.get("weight", 70); goal = ib.get("goal", "增肌")
    factor = {"增肌": 2.0, "減脂": 2.2, "增肌減脂": 2.2, "維持": 1.6}.get(goal, 2.0)
    act = ib.get("activity","")
    if act=="中": factor=min(factor,1.8)
    elif act=="低": factor=min(factor,1.6)
    return round(w * factor)

def today_totals(user):
    c = db(); row = c.execute(
        "SELECT COALESCE(SUM(kcal),0),COALESCE(SUM(p),0),COALESCE(SUM(c),0),COALESCE(SUM(f),0) FROM meals WHERE user=? AND day=?",
        (user, str(date.today()))).fetchone(); c.close(); return row

TFDA={}
try: TFDA=json.load(open(os.path.join(os.path.dirname(__file__),"foods_tfda.json")))
except Exception: pass

def estimate_text(text):
    kcal=p=c=f=0; hits=[]
    for name,info in TFDA.items():
        per=info["per100g"]; portion=info["portion_g"]
        for m in re.finditer(re.escape(name)+r"\s*(\d+(?:\.\d+)?)?\s*(份|個|顆|杯|碗|片|g|克)?", text):
            n=float(m.group(1) or 1); grams=n if m.group(2) in ("g","克") else n*portion
            kcal+=per["kcal"]*grams/100; p+=per["protein"]*grams/100; c+=per["carb"]*grams/100; f+=per["fat"]*grams/100
            hits.append(f"{name}{grams:g}g(食藥署{info['tfda_id']})")
    for name,(k,pr,ca,fa) in FOODS.items():
        if name in TFDA: continue
        for m in re.finditer(re.escape(name)+r"\s*(\d+(?:\.\d+)?)?\s*(份|個|顆|杯|碗|片|g|克)?", text):
            n = float(m.group(1) or 1)
            if m.group(2) in ("g","克"): n = n/100
            kcal+=k*n; p+=pr*n; c+=ca*n; f+=fa*n; hits.append(f"{name}×{n:g}")
    return (kcal,p,c,f,hits) if hits else None

PROMPT=('先判斷圖片類型：若是InBody身體組成報告，只回JSON {"type":"inbody","bmr":基礎代謝數字,"tdee":每日必須消耗量數字,"weight":體重或空,"muscle":骨骼肌或空,"fat_pct":體脂率或空}。若是運動App截圖（Apple健身/Nike Run/Keep等，含運動時間、距離、卡路里），只回JSON {"type":"exercise","kind":"項目","minutes":分鐘數字,"kcal":數字,"date":"YYYY-MM-DD或空"}。否則逐項計算這餐營養：先在心裡逐一估算每樣食物的熱量與蛋白質再加總，不可漏算任何一項，'
'尤其肉類（帶皮雞腿肉每100g約190kcal蛋白質19g脂肪12g、雞胸117kcal蛋白質23g、板豆腐96kcal蛋白質10g、'
'雞蛋每顆約75kcal蛋白質7g、熟飯每100g約150kcal、豆漿每100ml約35kcal蛋白質3.6g、燙青菜每100g約30kcal）。'
'克數以標籤或使用者寫的為準（未註明生熟以熟重計）。加總後檢查 kcal 應約等於 蛋白質*4+碳水*4+脂肪*9。'
'只回JSON: {"kcal":數字,"protein":克,"carb":克,"starch":澱粉克,"fat":克,"fiber":膳食纖維克,"confidence":"高/中/低","items":"食物清單含克數"}')
def llm_text(prompt):
    if not GEMINI_KEY: return None
    body={"contents":[{"parts":[{"text":prompt}]}]}
    for model in ("gemini-3.5-flash-lite","gemini-3.5-flash","gemini-flash-latest"):
        req=urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}",
            data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
        try:
            out=json.load(urllib.request.urlopen(req,timeout=60))
            t=out["candidates"][0]["content"]["parts"][0]["text"].strip()
            import re as _re
            t=_re.sub(r"\*\*(.+?)\*\*",r"\1",t); t=_re.sub(r"^\s*[*#]+\s*","・",t,flags=_re.M)
            return t
        except Exception: continue
    return None

def llm_estimate(text=None, image_b64=None):
    if GEMINI_KEY:
        parts=[{"text":PROMPT+(text or "估算照片中餐點")}]
        if image_b64: parts.append({"inline_data":{"mime_type":"image/jpeg","data":image_b64}})
        body={"contents":[{"parts":parts}]}
        import time as _t
        last=None
        for model in ("gemini-3.5-flash-lite","gemini-3.5-flash","gemini-flash-latest"):
            req=urllib.request.Request(
              f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}",
              data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
            try:
                out=json.load(urllib.request.urlopen(req,timeout=60)); last=None; break
            except Exception as e:
                last=e
                if getattr(e,"code",0) in (404,429,503): _t.sleep(2); continue
                raise
        if last: raise last
        txt=out["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(txt[txt.index("{"):txt.rindex("}")+1])
    if not OPENAI_KEY: return None
    prompt = ("估算這餐營養，只回JSON: {\"kcal\":數字,\"protein\":克,\"carb\":克,\"fat\":克,\"items\":\"食物清單\"}。"
              + (f"食物描述:{text}" if text else "看照片估算份量。"))
    content=[{"type":"text","text":prompt}]
    if image_b64: content.append({"type":"image_url","image_url":{"url":f"data:image/jpeg;base64,{image_b64}"}})
    req=urllib.request.Request("https://api.openai.com/v1/chat/completions",
        data=json.dumps({"model":"gpt-4o-mini","messages":[{"role":"user","content":content}]}).encode(),
        headers={"Authorization":f"Bearer {OPENAI_KEY}","Content-Type":"application/json"})
    try:
        r=json.load(urllib.request.urlopen(req,timeout=60))
        return json.loads(re.search(r"\{.*\}",r["choices"][0]["message"]["content"],re.S).group())
    except Exception: return None

def reply(token, text):
    req=urllib.request.Request("https://api.line.me/v2/bot/message/reply",
        data=json.dumps({"replyToken":token,"messages":[{"type":"text","text":text[:4900]}]}).encode(),
        headers={"Authorization":f"Bearer {TOKEN}","Content-Type":"application/json"})
    urllib.request.urlopen(req,timeout=30)

def loading(user):
    try:
        req=urllib.request.Request("https://api.line.me/v2/bot/chat/loading/start",
            data=json.dumps({"chatId":user,"loadingSeconds":20}).encode(),
            headers={"Authorization":f"Bearer {TOKEN}","Content-Type":"application/json"})
        urllib.request.urlopen(req,timeout=10)
    except Exception: pass

def download_image(mid):
    req=urllib.request.Request(f"https://api-data.line.me/v2/bot/message/{mid}/content",
        headers={"Authorization":f"Bearer {TOKEN}"})
    return base64.b64encode(urllib.request.urlopen(req,timeout=30).read()).decode()

def advice(user):
    c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
    kcal,p,carb,fat = today_totals(user)
    if not row:
        return f"📊 今日進度\n\n熱量：{kcal:.0f} kcal\n蛋白質：{p:.0f}g\n碳水：{carb:.0f}g\n脂肪：{fat:.0f}g\n\n還沒設定個人資料，傳「個人設定」看填寫格式，我就能算每日目標。"
    ib=json.loads(row[0]); target=protein_target(ib); left=target-p
    kt,pt,ct,ft=daily_targets(user)
    msg=(f"📊 今日進度\n\n熱量：{kcal:.0f} / {kt} kcal（還差 {max(kt-kcal,0):.0f}）\n"
         f"蛋白質：{p:.0f} / {target}g\n碳水：{carb:.0f} / {ct}g\n脂肪：{fat:.0f} / {ft}g\n\n")
    if left>0:
        msg+=f"還缺蛋白質 {left:.0f}g，建議補：\n・雞胸肉約 {round(left/31*100)}g\n・或蛋白粉 {max(1,round(left/24))} 份\n・或希臘優格 {max(1,round(left/17))} 杯"
    else: msg+="✅ 蛋白質已達標，讚！\n注意總熱量與水分。"
    return msg

def handle(ev):
    if ev.get("type")=="postback":
        user=ev["source"].get("userId","unknown"); data=ev["postback"]["data"]; token=ev["replyToken"]
        parts=data.split(":"); act,mid=parts[0],parts[1]
        if act=="scale":
            f=float(parts[2]); c=db(); row=c.execute("SELECT kcal,p,c,f,note FROM meals WHERE id=? AND user=?",(mid,user)).fetchone()
            if row:
                k,p,carb,fat,note=[row[0]*f,row[1]*f,row[2]*f,row[3]*f,row[4]]
                c.execute("UPDATE meals SET kcal=?,p=?,c=?,f=? WHERE id=? AND user=?",(k,p,carb,fat,mid,user)); c.commit(); c.close()
                try: reply_flex(token,f"份量已調整 #{mid}",meal_card(int(mid),note,k,p,carb,fat,today=(*today_totals(user),*daily_targets(user))))
                except Exception: reply(token,f"份量已調整 #{mid}：{k:.0f} kcal\n\n"+advice(user))
            return
        if act=="delex":
            c=db(); c.execute("DELETE FROM exercise WHERE id=? AND user=?",(mid,user)); c.commit(); c.close()
            reply(token,f"已刪除運動紀錄 #{mid}。"); return
        if act=="deleteall":
            c=db(); c.execute("DELETE FROM meals WHERE user=? AND day=?",(user,str(date.today()))); c.execute("DELETE FROM imghash WHERE user=? AND day=?",(user,str(date.today()))); c.commit(); c.close()
            reply(token,"今日餐點已全部刪除。\n\n"+advice(user)); return
        if act=="delete":
            c=db(); c.execute("CREATE TABLE IF NOT EXISTS trash(id INTEGER PRIMARY KEY AUTOINCREMENT,user TEXT,data TEXT)")
            row=c.execute("SELECT day,kcal,p,c,f,note FROM meals WHERE id=? AND user=?",(mid,user)).fetchone()
            if row: c.execute("INSERT INTO trash(user,data) VALUES(?,?)",(user,json.dumps(row)))
            c.execute("DELETE FROM meals WHERE id=? AND user=?",(mid,user)); c.commit(); c.close()
            reply(token,f"已移除餐點 #{mid}。\n"+advice(user))
        elif act=="edit":
            c=db(); row=c.execute("SELECT note FROM meals WHERE id=? AND user=?",(mid,user)).fetchone(); c.close()
            note=row[0] if row else ""
            reply(token,f"✏️ 編輯 #{mid}\n\n長按複製下面這段，改克數或增刪項目後傳回來，我就重新計算：\n\n改 #{mid} {note}")
        return
    if ev.get("type")=="follow":
        reply(ev["replyToken"],"歡迎使用凱蒂斯飲控營養！先完成個人設定我才能算你的每日目標，傳一句就可以：\ninbody 體重50 身高160 生日1997/12/3 骨骼肌19 體脂25 目標增肌減脂 女生 訓練量中\n（數字換成你的；目標可選增肌/減脂/增肌減脂/維持，訓練量低/中/高）\n之後傳餐點照片或文字，我就幫你算營養。"); return
    if ev.get("type")!="message": return
    src=ev["source"]; user=src.get("userId","unknown"); msg=ev["message"]; token=ev["replyToken"]
    # 群組/聊天室：只回應有 @ 機器人的訊息；圖片無法@，群組圖片一律處理可改 False
    if src.get("type") in ("group","room") and msg["type"]=="text":
        mentionees=(msg.get("mention") or {}).get("mentionees",[])
        if not any(m.get("isSelf") for m in mentionees): return
    loading(user)
    if msg["type"]=="image":
        iset=msg.get("imageSet") or {}
        if iset.get("total",1)>1 and iset.get("index",1)>1:
            reply(token,"這張和上一張是同一餐相簿，已合併計算，不重複記錄。"); return
        img=download_image(msg["id"])
        h=hashlib.sha256(img.encode()).hexdigest()[:16]
        c=db(); c.execute("CREATE TABLE IF NOT EXISTS imghash(user TEXT, h TEXT, day TEXT)")
        dup=c.execute("SELECT 1 FROM imghash WHERE user=? AND h=? AND day=?",(user,h,str(date.today()))).fetchone()
        if dup: c.close(); reply(token,"這張照片今天已記錄過，不重複計算。"); return
        c.close()
        try: est=llm_estimate(image_b64=img)
        except Exception as e:
            detail=""
            if hasattr(e,"read"):
                try: detail=e.read().decode()[:300]
                except Exception: pass
            print("IMG ERR",e,detail); reply(token,"照片辨識暫時忙碌中，請稍後再傳一次，或補一句文字（例：雞胸150g 白飯1碗）我馬上算。"); return
        if not est:
            reply(token,"收到照片了！目前沒設定影像辨識金鑰，請補一句文字（例：雞胸1份 白飯1碗），我馬上算。"); return
        if est.get("type")=="inbody":
            c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); ib=json.loads(row[0]) if row else {}
            for k in ("bmr","tdee","weight","muscle","fat_pct"):
                if est.get(k): ib[k]=est[k]
            c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
            kt,pt,ct,ft=daily_targets(user)
            reply(token,f"📋 InBody 已更新\n\n基礎代謝 BMR：{ib.get('bmr','-')} kcal\n每日消耗 TDEE：{ib.get('tdee','-')} kcal\n\n每日目標\n熱量 {kt} kcal｜蛋白質 {pt}g\n碳水 {ct}g｜脂肪 {ft}g\n\n調整配比：傳「配比 蛋白30 碳水45 脂肪25」"); return
        if est.get("type")=="exercise":
            d=est.get("date") or str(date.today())
            c=db(); c.execute("INSERT INTO exercise(user,day,kind,minutes) VALUES(?,?,?,?)",(user,d,est.get("kind","運動"),float(est.get("minutes",0)))); c.commit(); c.close()
            reply(token,f"🏃 已從截圖記錄運動\n\n日期：{d}\n項目：{est.get('kind','運動')}\n時間：{est.get('minutes',0):.0f} 分鐘\n消耗：{est.get('kcal',0):.0f} kcal\n\n傳「週報」可查看彙總。"); return
        kcal,p,carb,fat,items=est["kcal"],est["protein"],est["carb"],est["fat"],est.get("items","照片餐點")
        c=db(); c.execute("INSERT INTO imghash VALUES(?,?,?)",(user,h,str(date.today()))); c.commit(); c.close()
    elif msg["type"]=="text":
        text=re.sub(r"@\S+","",msg["text"]).strip()
        if text.lower().startswith("inbody"):
            ib={}
            for k,pat in [("weight",r"體重\s*([\d.]+)"),("muscle",r"骨骼肌\s*([\d.]+)"),("fat_pct",r"體脂\s*([\d.]+)")]:
                m=re.search(pat,text);  ib[k]=float(m.group(1)) if m else ib.get(k)
            ib["goal"]=next((g for g in ("增肌減脂","增肌","減脂","維持") if g in text),"增肌")
            ib["level"]=next((g for g in ("初階","中階","進階") if g in text),"初階")
            ib["gender"]="女" if ("女生" in text or "女性" in text) else "男" if ("男生" in text or "男性" in text) else ib.get("gender","未設定")
            ib["activity"]=next((a for a in ("高","中","低") if f"訓練量{a}" in text or f"活動量{a}" in text), ib.get("activity","中"))
            mh=re.search(r"身高\s*([\d.]+)",text); ib["height"]=float(mh.group(1)) if mh else ib.get("height")
            mb=re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})",text)
            ib["birth"]=f"{mb.group(1)}-{int(mb.group(2)):02d}-{int(mb.group(3)):02d}" if mb else ib.get("birth")
            c=db(); c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
            bad=[k for k,v,lo,hi in [("體重",ib.get("weight"),30,250),("骨骼肌",ib.get("muscle"),5,80),("體脂",ib.get("fat_pct"),3,60),("身高",ib.get("height"),100,220)] if v is not None and not lo<=v<=hi]
            if bad: reply(token,f"{'、'.join(bad)} 數值看起來不合理，請確認後重新傳一次。"); return
            reply(token,f"InBody 已存：體重{ib.get('weight')}kg 骨骼肌{ib.get('muscle')}kg 體脂{ib.get('fat_pct')}% 目標{ib['goal']}\n每日蛋白質目標約 {protein_target(ib)}g（體重×{'2.0' if ib['goal']=='增肌' else '2.2' if ib['goal'] in ('減脂','增肌減脂') else '1.6'}）"); return
        if text in ("個人設定","設定"):
            c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone()
            w=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 3",(user,)).fetchall(); c.close()
            ib=json.loads(row[0]) if row else {}
            reply(token,"⚙ 個人設定\n\n"
              f"性別：{ib.get('gender','未設定')}\n身高：{ib.get('height','未設定')} cm\n生日：{ib.get('birth','未設定')}\n\n"
              f"體重：{ib.get('weight','未設定')} kg\n骨骼肌：{ib.get('muscle','未設定')} kg\n體脂：{ib.get('fat_pct','未設定')} %\n\n"
              f"目標：{ib.get('goal','未設定')}\n訓練量：{ib.get('activity','中')}\n運動難度：{ib.get('level','初階')}\n\n"
              +("近期體重\n"+"\n".join(f"・{d}　{x} kg" for d,x in w)+"\n\n" if w else "")
              +"【修改方式】\n傳一句即可，例如：\ninbody 體重50 身高160 生日1997/12/3 骨骼肌19 體脂25 目標增肌減脂 女生 訓練量中\n\n記錄體重：體重 50.5"); return
        m=re.match(r"難度(初階|中階|進階)",text)
        if m:
            c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone()
            ib=json.loads(row[0]) if row else {}; ib["level"]=m.group(1)
            c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
            reply(token,f"運動難度已設為{m.group(1)}，之後「運動」建議會依此調整。"); return
        m=re.match(r"配比\s*蛋白(\d+)\s*碳水(\d+)\s*脂肪(\d+)",text)
        if m:
            pr,cr,fr=map(int,m.groups())
            if pr+cr+fr!=100: reply(token,f"三者加總要等於100%（目前{pr+cr+fr}%）。"); return
            c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); ib=json.loads(row[0]) if row else {}
            ib["macro"]=[pr,cr,fr]; c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
            kt,pt,ct,ft=daily_targets(user)
            reply(token,f"✅ 營養配比已設定\n\n蛋白質 {pr}%：{pt}g\n碳水 {cr}%：{ct}g\n脂肪 {fr}%：{ft}g\n每日熱量：{kt} kcal"); return
        m=re.match(r"(?i)tdee\s*(\d+)?",text)
        if m:
            c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone()
            ib=json.loads(row[0]) if row else {}
            if m.group(1):
                ib["tdee"]=int(m.group(1)); c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit()
            c.close()
            kt,pt,ct,ft=daily_targets(user)
            warn="\n\n⚠️ 這個熱量低於基礎代謝附近，長期可能掉肌肉、影響荷爾蒙與訓練表現，建議至少 BMR×1.2 以上。" if kt<1400 else ""
            reply(token,f"🔥 TDEE 與每日目標\n\n每日熱量目標：{kt} kcal"+("（手動設定）" if ib.get("tdee") else "（依身高年齡體重訓練量估算，增肌減脂已扣100）")+
                  f"\n蛋白質：{pt}g\n碳水：{ct}g\n脂肪：{ft}g{warn}\n\n手動設定：傳「TDEE 1800」\n恢復自動：傳「TDEE 0」" if m.group(1)!="0" else "已恢復自動估算。")
            if m.group(1)=="0":
                ib.pop("tdee",None); c=db(); c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
            return
        if text in ("今日","今天","進度"): reply(token,advice(user)); return
        if text in ("幫助","help","指令","說明","怎麼用"):
            reply(token,'📖 使用說明\n\n【記錄飲食】\n・傳餐點照片\n・傳文字：雞胸150g 白飯1碗\n・補登：昨天吃了雞胸150g\n\u3000或 12/22 雞胸150g\n\n【修正】\n・點圖卡「修正這餐」複製改克數\n・改 #編號 紫米飯80g 其他不變\n・刪 #編號／全數刪除\n・重新計算：清除照片去重\n\n【查詢】\n・今日／食譜／週報\n・傳日期：2026-12-22\n\n【運動】\n・運動：今日個人化課表\n・運動紀錄 重訓60分鐘\n・補登：運動紀錄 12/22 羽球90分鐘\n\n【其他】\n・建議食譜／個人設定\n・體重 50.5\n・選單'); return
        import datetime as _dt
        m=re.match(r"(?:改|加|刪項目|移除項目)\s*#?(\d+)\s+(.+)",text)
        if m:
            mid,corr=m.group(1),m.group(2)
            c=db(); old=c.execute("SELECT note FROM meals WHERE id=? AND user=?",(mid,user)).fetchone(); c.close()
            if not old: reply(token,f"找不到 #{mid} 這餐，傳「食譜」看今日編號。"); return
            est=llm_estimate(text=f"原餐點：{old[0]}。使用者修正：{text}。依修正增刪或調整項目，其他食物與克數保持不變，重新估算完整一餐。")
            if est:
                kcal,p,carb,fat,items=est["kcal"],est["protein"],est["carb"],est["fat"],est.get("items",corr)
                c=db(); c.execute("UPDATE meals SET kcal=?,p=?,c=?,f=?,note=? WHERE id=? AND user=?",(kcal,p,carb,fat,items,mid,user)); c.commit(); c.close()
                try: reply_flex(token,f"已修正 #{mid}",meal_card(int(mid),items,kcal,p,carb,fat,est,today=(*today_totals(user),*daily_targets(user))))
                except Exception: reply(token,f"已修正 #{mid}：{items}\n{kcal:.0f} kcal 蛋白質 {p:.0f}g\n\n"+advice(user))
                return
            reply(token,"修正暫時失敗，請稍後再試。"); return
        m=re.match(r"份量\s*#?(\d+)\s*(\d+)%",text)
        if m:
            f=int(m.group(2))/100; c=db(); row=c.execute("SELECT kcal,p,c,f,note FROM meals WHERE id=? AND user=?",(m.group(1),user)).fetchone()
            if row:
                k,p,carb,fat,note=row[0]*f,row[1]*f,row[2]*f,row[3]*f,row[4]
                c.execute("UPDATE meals SET kcal=?,p=?,c=?,f=? WHERE id=? AND user=?",(k,p,carb,fat,m.group(1),user)); c.commit(); c.close()
                try: reply_flex(token,"份量已調整",meal_card(int(m.group(1)),note,k,p,carb,fat,today=(*today_totals(user),*daily_targets(user))))
                except Exception: reply(token,f"份量已調整為 {m.group(2)}%：{k:.0f} kcal\n\n"+advice(user))
            return
        if text in ("復原","還原","undo"):
            c=db(); c.execute("CREATE TABLE IF NOT EXISTS trash(id INTEGER PRIMARY KEY AUTOINCREMENT,user TEXT,data TEXT)")
            row=c.execute("SELECT id,data FROM trash WHERE user=? ORDER BY rowid DESC LIMIT 1",(user,)).fetchone()
            if not row: c.close(); reply(token,"沒有可復原的刪除紀錄。"); return
            d=json.loads(row[1]); c.execute("INSERT INTO meals(user,day,kcal,p,c,f,note) VALUES(?,?,?,?,?,?,?)",(user,*d))
            c.execute("DELETE FROM trash WHERE id=?",(row[0],)); c.commit(); c.close()
            reply(token,f"已復原：{d[5]}（{d[0]}）\n\n"+advice(user)); return
        if text in ("刪體重","刪除體重"):
            c=db(); row=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 1",(user,)).fetchone()
            if row: c.execute("DELETE FROM weights WHERE user=? AND day=? AND weight=?",(user,row[0],row[1])); c.commit()
            c.close(); reply(token,f"已刪除最近一筆體重紀錄：{row[0]} {row[1]}kg" if row else "沒有體重紀錄。"); return
        if text in ("重新計算","清除去重"):
            c=db(); c.execute("DELETE FROM imghash WHERE user=?",(user,)); c.commit(); c.close()
            reply(token,"已清除照片去重紀錄，同一張照片可以重新傳了。"); return
        if text in ("全數刪除","全部刪除","清空今日"):
            c=db(); c.execute("DELETE FROM meals WHERE user=? AND day=?",(user,str(date.today()))); c.execute("DELETE FROM imghash WHERE user=? AND day=?",(user,str(date.today()))); c.commit(); c.close()
            reply(token,"今日餐點已全部刪除。\n\n"+advice(user)); return
        if text.startswith("刪"):
            ids=re.findall(r"#?(\d+)",text)
            if ids:
                c=db()
                for i in ids: c.execute("DELETE FROM meals WHERE id=? AND user=?",(i,user))
                c.commit(); c.close()
                reply(token,f"已刪除 {len(ids)} 餐。\n"+advice(user)); return
        if text in ("menu","選單","功能"):
            reply(token,"📋 功能選單\n\n【紀錄】\n・傳餐點照片或文字：計算營養\n・運動紀錄 跑步30分鐘\n・體重 50.5\n\n【查詢】\n・今日：今日進度\n・食譜：今日餐點（可點按鈕刪除）\n・週報：近 7 天彙總\n\n【設定】\n・個人設定\n・建議食譜\n・運動／有氧／重訓"); return
        if text in ("食譜","每日食譜"):
            c=db(); rows=c.execute("SELECT id,note,kcal,p FROM meals WHERE user=? AND day=? ORDER BY id",(user,str(date.today()))).fetchall(); c.close()
            if not rows: reply(token,"今天還沒有餐點紀錄，傳照片或文字我就幫你算。"); return
            contents=[{"type":"text","text":f"📅 {date.today()} 食譜","weight":"bold","size":"lg"}]
            for i,note,k,p in rows:
                contents.append({"type":"box","layout":"vertical","spacing":"xs","contents":[
                  {"type":"text","text":f"#{i} {note[:40]}","size":"sm","wrap":True},
                  {"type":"text","text":f"{k:.0f} kcal｜蛋白質 {p:.0f}g","size":"xs","color":"#888888"},
                  {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":f"刪除 #{i}","data":f"delete:{i}","displayText":f"刪除 #{i}"}}]})
            contents.append({"type":"button","style":"primary","color":"#DC2626","action":{"type":"postback","label":"刪除今日全部","data":"deleteall:today","displayText":"刪除今日全部"}})
            try: reply_flex(token,"今日食譜",{"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":contents}})
            except Exception: reply(token,day_report(user,str(date.today())))
            return
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}",text): reply(token,day_report(user,text)); return
        if text=="週報":
            c=db(); rows=c.execute("SELECT day,SUM(kcal),SUM(p) FROM meals WHERE user=? AND day>=date('now','-6 days') GROUP BY day ORDER BY day",(user,)).fetchall()
            ex=c.execute("SELECT day,kind,minutes FROM exercise WHERE user=? AND day>=date('now','-6 days') ORDER BY day",(user,)).fetchall(); c.close()
            if not rows and not ex: reply(token,"近7天沒有紀錄"); return
            exmap={}
            for d,k,mn in ex: exmap.setdefault(d,[]).append(f"{k}{mn:.0f}分")
            days=sorted(set([r[0] for r in rows])|set(exmap))
            mealmap={r[0]:(r[1],r[2]) for r in rows}
            lines=["📊 近 7 天週報\n"]
            for d in days:
                k,p=mealmap.get(d,(0,0))
                lines.append(f"{d[5:]}\n　熱量 {k:.0f} kcal｜蛋白質 {p:.0f}g\n　運動 {'、'.join(exmap.get(d,['無']))}\n")
            total_min=sum(mn for _,_,mn in ex); ex_days=len(exmap)
            avg_p=sum(r[2] for r in rows)/max(len(rows),1)
            lines.append(f"【本週彙總】\n運動 {ex_days} 天共 {total_min:.0f} 分鐘\n平均蛋白質 {avg_p:.0f}g/天\n")
            if ex_days<3: lines.append("建議：運動天數偏少，先以每週3天、每次30分鐘為目標。")
            elif total_min>=150: lines.append("建議：運動量達標（每週150分鐘），注意蛋白質與休息。")
            else: lines.append("建議：運動習慣不錯，再拉長每次時間往每週150分鐘靠近。")
            reply(token,"\n".join(lines)); return
        m=re.match(r"體重\s*([\d.]+)",text)
        if m:
            c=db(); c.execute("INSERT INTO weights VALUES(?,?,?,?,?)",(user,str(date.today()),float(m.group(1)),None,None)); c.commit()
            rows=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 7",(user,)).fetchall(); c.close()
            reply(token,"⚖ 體重紀錄\n\n"+"\n".join(f"{d}：{w}kg" for d,w in rows)); return
        m=re.match(r"改運動\s*#?(\d+)\s+(.+)",text)
        if m:
            rest=m.group(2); mm=re.search(r"(\d+)\s*分鐘",rest)
            kind=re.sub(r"\d+\s*分鐘","",rest).strip()
            c=db()
            if mm: c.execute("UPDATE exercise SET minutes=? WHERE id=? AND user=?",(float(mm.group(1)),m.group(1),user))
            if kind: c.execute("UPDATE exercise SET kind=? WHERE id=? AND user=?",(kind,m.group(1),user))
            c.commit(); c.close(); reply(token,f"已修改運動紀錄 #{m.group(1)}。傳「運動清單」查看。"); return
        if text in ("運動清單","查運動","運動紀錄查詢"):
            c=db(); rows=c.execute("SELECT id,day,kind,minutes FROM exercise WHERE user=? ORDER BY day DESC,id DESC LIMIT 10",(user,)).fetchall(); c.close()
            if not rows: reply(token,"還沒有運動紀錄。"); return
            contents=[{"type":"text","text":"🏃 近期運動紀錄","weight":"bold","size":"lg"}]
            for i,d,k,mn in rows:
                contents.append({"type":"box","layout":"vertical","spacing":"xs","contents":[
                  {"type":"text","text":f"#{i} {d[5:]} {k} {mn:.0f}分鐘","size":"sm","wrap":True},
                  {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":f"刪除 #{i}","data":f"delex:{i}","displayText":f"刪除運動 #{i}"}}]})
            try: reply_flex(token,"運動紀錄",{"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":contents}})
            except Exception: reply(token,"\n".join(f"#{i} {d} {k} {mn:.0f}分鐘" for i,d,k,mn in rows))
            return
        if text.startswith(("運動紀錄","紀錄運動")):
            rest=re.sub(r"^(運動紀錄|紀錄運動)\s*","",text)
            dm=re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})",rest)
            d=dm.group(1) if dm else None
            if d and "/" in d: d=f"{date.today().year}-{int(d.split('/')[0]):02d}-{int(d.split('/')[1]):02d}"
            d=d or str(date.today())
            mm=re.search(r"(\d+)\s*分鐘",rest); minutes=float(mm.group(1)) if mm else 0
            kind=re.sub(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}|\d+\s*分鐘)","",rest).strip() or "運動"
            c=db(); c.execute("INSERT INTO exercise(user,day,kind,minutes) VALUES(?,?,?,?)",(user,d,kind,minutes)); c.commit(); c.close()
            reply(token,f"🏃 已記錄運動\n\n日期：{d}\n項目：{kind}\n時間：{minutes:.0f} 分鐘\n\n傳「週報」可查看彙總。"); return
        if text in ("運動","今日運動"):
            c=db(); ex=c.execute("SELECT day,kind,minutes FROM exercise WHERE user=? ORDER BY day DESC LIMIT 7",(user,)).fetchall()
            row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
            ib=json.loads(row[0]) if row else {}
            kcal,p,carb,fat=today_totals(user); kt,pt,ct,ft=daily_targets(user)
            prompt=(f"你是健身教練。使用者{ib.get('gender','')} {ib.get('weight','')}kg 骨骼肌{ib.get('muscle','')}kg 體脂{ib.get('fat_pct','')}%，"
                    f"目標{ib.get('goal','增肌減脂')}，訓練量{ib.get('activity','中')}，難度{ib.get('level','初階')}。"
                    f"近期運動紀錄：{ex or '無'}。今日蛋白質已吃{p:.0f}/{pt}g。"
                    f"今天{date.today()}。依紀錄判斷今天該練什麼、哪個部位較少練需加強，給今日課表：暖身、4-5個動作含組數次數、休息、有氧建議、蛋白質提醒。"
                    "繁體中文，不要開場白不要自我介紹，全文600字內。格式：🏋今日重點一句空行，【暖身】【課表】【有氧】【蛋白質】分段，動作一行一個含組數，段落間空行，禁用markdown符號如*或#。最後一句疼痛就停，附圖鑑連結 https://drchangray.com/strength-atlas")
            txt=llm_text(prompt)
            reply(token,txt or workout(user)); return
        if text=="有氧": reply(token,workout(user,"有氧")); return
        if text=="重訓": reply(token,workout(user,"重訓")); return
        if text=="建議食譜":
            c=db(); recent=c.execute("SELECT note FROM meals WHERE user=? ORDER BY id DESC LIMIT 10",(user,)).fetchall()
            row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
            ib=json.loads(row[0]) if row else {}
            kcal,p,carb,fat=today_totals(user); kt,pt,ct,ft=daily_targets(user)
            prompt=(f"你是營養師。使用者目標{ib.get('goal','增肌減脂')}，今日已吃{kcal:.0f}kcal蛋白質{p:.0f}g，"
                    f"目標{kt}kcal蛋白質{pt}g，還差熱量{max(kt-kcal,0):.0f}kcal、蛋白質{max(pt-p,0):.0f}g。"
                    f"近期常吃：{'、'.join(r[0][:20] for r in recent) or '無紀錄'}。"
                    f"今天日期{date.today()}，依日期變化菜色不要每天一樣。給3道補足缺口的食譜建議，"
                    "優先用使用者常吃的食材類型、變化烹調方式。每道含名稱、食材克數、蛋白質與熱量估算、1句做法。"
                    "繁體中文，不要開場白不要自我介紹，全文600字內。格式：🍳標題空行，每道用【菜名】開頭，食材、營養、做法各一行，段落間空行，禁用markdown符號如*或#。")
            txt=llm_text(prompt)
            reply(token,(txt or "🍳 補蛋白建議\n\n・雞胸 150g＋毛豆 100g\n　蛋白質約 50g")+"\n\n"+advice(user)); return
        meal_day=str(date.today())
        dm=re.match(r"(昨天|前天|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})\s*(?:吃了?|的)?\s*(.+)",text,re.S)
        if dm:
            from datetime import timedelta
            d=dm.group(1)
            if d=="昨天": meal_day=str(date.today()-timedelta(days=1))
            elif d=="前天": meal_day=str(date.today()-timedelta(days=2))
            elif "/" in d: meal_day=f"{date.today().year}-{int(d.split('/')[0]):02d}-{int(d.split('/')[1]):02d}"
            else: meal_day=d
            text=dm.group(2)
            if meal_day>str(date.today()): reply(token,f"日期 {meal_day} 是未來，還沒發生喔，請確認是不是打錯。"); return
        est=llm_estimate(text=text)
        if est: kcal,p,carb,fat,items=est["kcal"],est["protein"],est["carb"],est["fat"],est.get("items",text)
        else:
            r=estimate_text(text)
            if not r: reply(token,"我認不出這餐，換個寫法試試（例：雞胸1份 白飯1碗），或傳照片。"); return
            kcal,p,carb,fat,hits=r; items="、".join(hits)
    extra=est if isinstance(est,dict) and 'fiber' in est else None
    if msg["type"]=="image":
        c=db(); last=c.execute("SELECT id,note,kcal FROM meals WHERE user=? AND day=? ORDER BY id DESC LIMIT 1",(user,str(date.today()))).fetchone(); c.close()
        if last:
            keys=["豆腐","蛋","雞","飯","青菜","牛肉","豬肉","魚","蝦","麵","地瓜","優格","豆漿","牛奶"]
            overlap=sum(1 for k in keys if k in items and k in (last[1] or ""))
            if overlap>=3 and abs(kcal-last[2])<=max(120,last[2]*0.3):
                reply(token,f"這張看起來和剛才那餐（#{last[0]} {last[1]}）是同一餐，已去重不重複記錄。若是新的一餐，傳「改 #{last[0]} ...」或先刪掉舊的。"); return
    c=db(); cur=c.execute("INSERT INTO meals(user,day,kcal,p,c,f,note) VALUES(?,?,?,?,?,?,?)",(user,globals().get("meal_day",str(date.today())) if False else (meal_day if "meal_day" in dir() else str(date.today())),kcal,p,carb,fat,items)); meal_id=cur.lastrowid; c.commit(); c.close()
    try: reply_flex(token, f"{items} {kcal:.0f}kcal 蛋白質(Protein){p:.0f}g", meal_card(meal_id,items,kcal,p,carb,fat,extra,today=(*today_totals(user),*daily_targets(user))))
    except Exception: reply(token,f"🍽 {items} #{meal_id}\n{kcal:.0f} kcal 蛋白質(Protein) {p:.0f}g 碳水(Carbs) {carb:.0f}g 脂肪(Fat) {fat:.0f}g\n"+advice(user))


def reply_flex(token, alt, contents):
    req=urllib.request.Request("https://api.line.me/v2/bot/message/reply",
        data=json.dumps({"replyToken":token,"messages":[{"type":"flex","altText":alt,"contents":contents}]}).encode(),
        headers={"Authorization":f"Bearer {TOKEN}","Content-Type":"application/json"})
    urllib.request.urlopen(req,timeout=30)

def daily_targets(user):
    c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
    ib=json.loads(row[0]) if row else {}
    w=ib.get("weight",60); act=ib.get("activity","中")
    if ib.get("height") and ib.get("birth"):
        b=date.fromisoformat(ib["birth"]); age=date.today().year-b.year-((date.today().month,date.today().day)<(b.month,b.day))
        bmr=10*w+6.25*ib["height"]-5*age+(5 if ib.get("gender")=="男" else -161)
        kcal_t=int(bmr*{"低":1.3,"中":1.45,"高":1.6}.get(act,1.45))
    else:
        kcal_t=int(w*{"低":30,"中":33,"高":36}.get(act,33))
    if ib.get("tdee"): kcal_t=int(ib["tdee"])
    elif ib.get("goal") in ("減脂","增肌減脂"): kcal_t-=100
    if ib.get("macro"):
        pr,cr,fr=ib["macro"]; p_t=int(kcal_t*pr/100/4); carb_t=int(kcal_t*cr/100/4); fat_t=int(kcal_t*fr/100/9)
    else:
        p_t=protein_target(ib) if ib else 90
        fat_t=int(kcal_t*0.28/9); carb_t=int((kcal_t-p_t*4-fat_t*9)/4)
    return kcal_t,p_t,carb_t,fat_t

def meal_card(meal_id, items, kcal, p, carb, fat, extra=None, today=None):
    def row(label, val, color):
        return {"type":"box","layout":"horizontal","contents":[
            {"type":"text","text":label,"size":"sm","color":"#555555","flex":2},
            {"type":"text","text":val,"size":"sm","align":"end","weight":"bold","color":color,"flex":3,"wrap":True}]}
    return {"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":[
        {"type":"text","text":"餐飲名稱 (Meal)","size":"xs","color":"#888888"},
        {"type":"text","text":items[:60],"weight":"bold","size":"lg","wrap":True},
        {"type":"text","text":"本餐營養摘要 (Nutrition)","size":"sm","weight":"bold"},
        {"type":"text","text":f"{kcal:.0f} kcal","size":"xxl","weight":"bold"},
        {"type":"separator"},
        row("蛋白質 (Protein)",f"{p:.0f}g","#2563EB"),
        row("碳水 (Carbs)",f"{carb:.0f}g","#059669"),
        row("脂肪 (Fat)",f"{fat:.0f}g","#DC2626"),
        *([row("澱粉 (Starch)",f"{extra['starch']:.0f}g","#D97706"),
           row("膳食纖維 (Fiber)",f"{extra['fiber']:.0f}g","#7C3AED"),
           row("估算信心",str(extra.get("confidence","中")),"#111111")] if extra else []),
        *([{"type":"separator"},
           {"type":"text","text":"今日進度 (Today)","size":"sm","weight":"bold"},
           row("熱量",f"{today[0]:.0f}/{today[4]} ({today[0]/today[4]*100:.0f}%)","#111111"),
           row("還差熱量",f"{max(today[4]-today[0],0):.0f} kcal" if today[4]>today[0] else f"超出{today[0]-today[4]:.0f} kcal","#111111"),
           row("蛋白質",f"{today[1]:.0f}/{today[5]}g ({today[1]/today[5]*100:.0f}%)","#2563EB"),
           row("碳水",f"{today[2]:.0f}/{today[6]}g ({today[2]/today[6]*100:.0f}%)","#059669"),
           row("脂肪",f"{today[3]:.0f}/{today[7]}g ({today[3]/today[7]*100:.0f}%)","#DC2626")] if today else []),
        {"type":"separator"}]},
      "footer":{"type":"box","layout":"vertical","spacing":"sm","contents":[
        {"type":"box","layout":"horizontal","spacing":"sm","contents":[
          {"type":"button","style":"primary","color":"#22C55E","height":"sm","action":{"type":"postback","label":"修正這餐","data":f"edit:{meal_id}","displayText":"修正這餐"}},
          {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":"移除這餐","data":f"delete:{meal_id}","displayText":"移除這餐"}}]}]}}


ATLAS="https://drchangray.com/strength-atlas"
WORKOUTS={
 "推(胸肩三頭)":["伏地挺身/臥推","肩推","側平舉","三頭下壓"],
 "拉(背二頭)":["划船","滑輪下拉/引體向上","臉拉","二頭彎舉"],
 "腿":["深蹲","羅馬尼亞硬舉","腿推","小腿提踵"],
 "全身":["深蹲","伏地挺身/臥推","划船","棒式"],
}
LEVELS={"初階":("2-3組 × 10-12下","休息90秒","有氧快走20-30分鐘"),
        "中階":("3-4組 × 8-12下","休息60-90秒","有氧慢跑/單車30-40分鐘"),
        "進階":("4-5組 × 6-10下","休息60秒","間歇跑/坡度走40-50分鐘")}
def workout(user, kind=None):
    c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
    ib=json.loads(row[0]) if row else {}; level=ib.get("level","初階"); goal=ib.get("goal","增肌")
    sets,rest,cardio=LEVELS[level]
    import datetime as _dt; wd=_dt.date.today().weekday()
    split=list(WORKOUTS)[wd%len(WORKOUTS)]
    if kind=="有氧" or (kind is None and goal=="減脂" and wd in (1,3,5)):
        return f"🏃 今日有氧 (Cardio)｜難度{level}\n{cardio}，強度以能說短句為準。\n訓練後記得補蛋白質(Protein)。疼痛就停。"
    ex="\n".join(f"{i+1}. {e} {sets}" for i,e in enumerate(WORKOUTS[split]))
    return (f"🏋 今日重訓 (Strength)｜{split}｜難度{level}\n{ex}\n{rest}，動作控制優先、留1-3下餘力。\n"
            f"動作圖解參考重訓圖鑑：{ATLAS}\n疼痛就停；第一次操作請教練協助。")
def day_report(user, day):
    c=db(); rows=c.execute("SELECT id,note,kcal,p,c,f FROM meals WHERE user=? AND day=? ORDER BY id",(user,day)).fetchall(); c.close()
    if not rows:
        c=db(); ex=c.execute("SELECT kind,minutes FROM exercise WHERE user=? AND day=?",(user,day)).fetchall(); c.close()
        return f"📅 {day} 只有運動紀錄："+"、".join(f"{k}{m:.0f}分鐘" for k,m in ex) if ex else f"{day} 沒有紀錄"
    lines=[f"📅 {day} 食譜 (Meals)"]
    tk=tp=tc=tf=0
    for i,note,k,p,carb,f in rows:
        lines.append(f"#{i} {note}｜{k:.0f}kcal 蛋白質(Protein){p:.0f}g")
        tk+=k; tp+=p; tc+=carb; tf+=f
    lines.append(f"\n合計\n熱量：{tk:.0f} kcal\n蛋白質：{tp:.0f}g\n碳水：{tc:.0f}g\n脂肪：{tf:.0f}g")
    c=db(); ex=c.execute("SELECT kind,minutes FROM exercise WHERE user=? AND day=?",(user,day)).fetchall(); c.close()
    if ex: lines.append("🏃 運動 (Exercise)："+ "、".join(f"{k}{m:.0f}分鐘" for k,m in ex))
    lines.append("修正：傳「改 #編號 雞胸150g」；刪除：傳「刪 #編號」")
    return "\n".join(lines)

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body=self.rfile.read(int(self.headers.get("Content-Length",0)))
        sig=self.headers.get("x-line-signature","")
        expect=base64.b64encode(hmac.new(SECRET.encode(),body,hashlib.sha256).digest()).decode()
        if SECRET and not hmac.compare_digest(sig,expect):
            self.send_response(403); self.end_headers(); return
        for ev in json.loads(body or b"{}").get("events",[]):
            try: handle(ev)
            except Exception as e: print("ERR",e)
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"LINE nutrition bot ok")
    def log_message(self,*a): pass

if __name__=="__main__":
    port=int(os.environ.get("PORT",8080)); print(f"listening :{port}")
    HTTPServer(("0.0.0.0",port),H).serve_forever()
