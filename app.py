#!/usr/bin/env python3
"""LINE 群組營養機器人：@機器人 + 文字/照片 -> 營養比例（著重蛋白質）+ InBody 當日建議。
環境變數：LINE_CHANNEL_SECRET, LINE_CHANNEL_ACCESS_TOKEN
選用：GEMINI_API_KEY 或 OPENAI_API_KEY（判斷意圖、照片辨識與食物估算；沒設定時只能用固定用語與內建食物表）
選用：DATABASE_URL（Postgres；沒設定時用本機 SQLite，重新部署可能遺失資料）
"""
import base64, collections, hashlib, hmac, json, os, re, sqlite3, threading, time, traceback, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone, timedelta
class _TWDate(date):
    @classmethod
    def today(cls): return (datetime.now(timezone.utc)+timedelta(hours=8)).date()
date=_TWDate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
        if q.startswith(("INSERT INTO meals","INSERT INTO exercise")): q+=" RETURNING id"
        self.cur.execute(q, params)
        if "RETURNING id" in q: self.lastrowid=self.cur.fetchone()[0]
        return self
    def fetchone(self): return self.cur.fetchone()
    def fetchall(self): return self.cur.fetchall()
    def commit(self): self.conn.commit()
    def close(self): self.conn.close()

_db_ready=set(); _db_lock=threading.Lock()
TABLES=("CREATE TABLE IF NOT EXISTS inbody(user TEXT PRIMARY KEY, data TEXT)",
    "CREATE TABLE IF NOT EXISTS meals(id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, day TEXT, kcal REAL, p REAL, c REAL, f REAL, note TEXT)",
    "CREATE TABLE IF NOT EXISTS exercise(id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, day TEXT, kind TEXT, minutes REAL)",
    "CREATE TABLE IF NOT EXISTS weights(user TEXT, day TEXT, weight REAL, muscle REAL, fat_pct REAL)",
    "CREATE TABLE IF NOT EXISTS photos(user TEXT, h TEXT, day TEXT, meal_id INTEGER)",
    "CREATE TABLE IF NOT EXISTS trash(id INTEGER PRIMARY KEY AUTOINCREMENT,user TEXT,data TEXT)",
    "CREATE TABLE IF NOT EXISTS pending(user TEXT PRIMARY KEY, data TEXT)")
def db():
    c = PG() if DATABASE_URL else sqlite3.connect(DB, timeout=15)
    key=DATABASE_URL or DB
    if key not in _db_ready:
        with _db_lock:
            for t in TABLES: c.execute(t)
            c.commit(); _db_ready.add(key)
    return c

# ---------- 個人資料 ----------
RANGES={"weight":("體重",30,250),"muscle":("骨骼肌",5,80),"fat_pct":("體脂",3,60),"height":("身高",100,220),
        "bmr":("基礎代謝",500,4000),"tdee":("每日消耗",800,6000)}
CHOICES={"goal":("增肌減脂","增肌","減脂","維持"),"level":("初階","中階","進階"),"gender":("男","女"),"activity":("低","中","高")}
LABELS={"weight":"體重","muscle":"骨骼肌","fat_pct":"體脂","height":"身高","bmr":"基礎代謝","tdee":"每日消耗",
        "goal":"目標","level":"運動難度","gender":"性別","activity":"訓練量","birth":"生日"}

def num(v, default=0.0):
    """AI 可能回 450、"450"、"約450 kcal" 或 null，一律轉成數字。"""
    if isinstance(v,bool) or v is None: return default
    if isinstance(v,(int,float)): return float(v)
    m=re.search(r"-?\d+(?:\.\d+)?",str(v).replace(",",""))
    return float(m.group()) if m else default

def clean_profile(raw):
    """回傳 (合法欄位, 不合理的欄位名稱)；空值直接忽略。"""
    ok,bad={},[]
    for k,v in (raw or {}).items():
        if v in (None,"","未設定"): continue
        if k in RANGES:
            n=num(v,None); name,lo,hi=RANGES[k]
            if n is None or not lo<=n<=hi: bad.append(name)
            else: ok[k]=int(n) if k in ("tdee","bmr") else n
        elif k in CHOICES:
            v=str(v).replace("性","").replace("生","") if k=="gender" else str(v)
            if v in CHOICES[k]: ok[k]=v
        elif k=="birth":
            try:
                if 5<=(date.today()-date.fromisoformat(str(v))).days/365.25<=110: ok[k]=str(v)
                else: bad.append("生日")
            except ValueError: bad.append("生日")
        elif k=="macro": ok[k]=v
    return ok,bad

def load_profile(user):
    c=db(); row=c.execute("SELECT data FROM inbody WHERE user=?",(user,)).fetchone(); c.close()
    return clean_profile(json.loads(row[0]))[0] if row else {}

def save_profile(user, changes, remove=()):
    """只更新有提到的欄位，其他設定保留。"""
    ib={**load_profile(user),**changes}
    for k in remove: ib.pop(k,None)
    c=db(); c.execute("INSERT OR REPLACE INTO inbody VALUES(?,?)",(user,json.dumps(ib))); c.commit(); c.close()
    return ib

def parse_profile_text(text):
    raw={}
    for k,pat in [("weight",r"體重"),("height",r"身高"),("muscle",r"骨骼肌(?:重|量)?"),("fat_pct",r"體脂(?:率|肪率)?")]:
        m=re.search(pat+r"\s*[:：是為]?\s*(\d+(?:\.\d+)?)",text)
        if m: raw[k]=m.group(1)
    for k in ("goal","level"):
        v=next((g for g in CHOICES[k] if g in text),None)
        if v: raw[k]=v
    if re.search(r"女[生性]",text): raw["gender"]="女"
    elif re.search(r"男[生性]",text): raw["gender"]="男"
    m=re.search(r"(?:訓練量|活動量)\s*([低中高])",text)
    if m: raw["activity"]=m.group(1)
    m=re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})",text)
    if m: raw["birth"]=f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return raw

def goal_line(user):
    kt,pt,ct,ft=daily_targets(user)
    return f"每日目標\n熱量 {kt} kcal｜蛋白質 {pt}g\n碳水 {ct}g｜脂肪 {ft}g"

def protein_target(ib):
    w = ib.get("weight") or 60; goal = ib.get("goal", "增肌")
    factor = {"增肌": 2.0, "減脂": 2.2, "增肌減脂": 2.2, "維持": 1.6}.get(goal, 2.0)
    act = ib.get("activity","")
    if act=="中": factor=min(factor,1.8)
    elif act=="低": factor=min(factor,1.6)
    return round(w * factor)

def today_totals(user):
    c = db(); row = c.execute(
        "SELECT COALESCE(SUM(kcal),0),COALESCE(SUM(p),0),COALESCE(SUM(c),0),COALESCE(SUM(f),0) FROM meals WHERE user=? AND day=?",
        (user, str(date.today()))).fetchone(); c.close(); return row

# ---------- 日期 ----------
class FutureDate(ValueError): pass
_MEASURE="碗份個顆杯片塊根盤包條匙瓶罐盒"
DATE_PREFIX=re.compile(r"(今天|昨天|昨日|前天|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}(?![\d/]|\s*["+_MEASURE+r"]))\s*(?:吃了?|的)?\s*(.+)",re.S)

def parse_day(s):
    """今天/昨天/前天/2026-12-22/12/22 -> date。沒寫年份時取最近的過去，跨年也正確。"""
    s=str(s).strip(); today=date.today()
    rel={"今天":0,"昨天":1,"昨日":1,"前天":2}
    if s in rel: return today-timedelta(days=rel[s])
    a=[int(x) for x in re.split(r"[-/]",s)]
    if len(a)==3: d=datetime(*a).date()
    else:
        d=datetime(today.year,*a).date()
        if d>today:
            prev=datetime(today.year-1,*a).date()
            if (today-prev).days<=60: d=prev      # 1 月補登去年 12 月
    if d>today: raise FutureDate(f"日期 {d} 還沒到喔，請確認是不是打錯。")
    return d

def ai_day(v):
    try: return str(parse_day(v)) if v else str(date.today())
    except FutureDate: raise
    except (ValueError,TypeError): return str(date.today())

def day_tag(day): return "" if day==str(date.today()) else f"（{day}）"

# ---------- 內建食物表（沒設定 AI 金鑰時使用） ----------
TFDA={}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"foods_tfda.json"),encoding="utf-8") as _f: TFDA=json.load(_f)
except Exception as e: print("TFDA load failed",e)

_N=r"\d+/\d+|\d+(?:\.\d+)?|半|一|兩|二|三"
_U=r"公克|毫升|份|個|顆|杯|碗|片|ml|g|克"
_NAMES="|".join(re.escape(n) for n in sorted(set(FOODS)|set(TFDA),key=len,reverse=True))
_FOOD=re.compile(rf"(?:(?P<n1>{_N})\s*(?P<u1>{_U})\s*的?\s*(?P<a>{_NAMES})|(?P<b>{_NAMES}))(?!葉)肉?"
                 rf"(?:\s*約?\s*(?P<n2>{_N})\s*(?P<u2>{_U})?(?=$|[\s,，、;；+。)）]))?",re.I)
def _qty(s):
    if s is None: return 1.0
    if "/" in s:
        a,b=s.split("/"); return float(a)/(float(b) or 1)
    return {"半":0.5,"一":1.0,"兩":2.0,"二":2.0,"三":3.0}.get(s) or float(s)

def estimate_text(text):
    kcal=p=c=f=0; hits=[]
    for m in _FOOD.finditer(text):
        name=m.group("a") or m.group("b")
        n,u=(m.group("n1"),m.group("u1")) if m.group("a") else (m.group("n2"),m.group("u2"))
        n=_qty(n); weight=(u or "").lower() in ("g","克","公克","ml","毫升") or (not u and n>10)
        if name in TFDA:
            per=TFDA[name]["per100g"]; grams=n if weight else n*TFDA[name]["portion_g"]; k=grams/100
            kcal+=per["kcal"]*k; p+=per["protein"]*k; c+=per["carb"]*k; f+=per["fat"]*k
            hits.append(f"{name}{grams:g}g")
        else:
            if weight: n/=100
            a=FOODS[name]; kcal+=a[0]*n; p+=a[1]*n; c+=a[2]*n; f+=a[3]*n; hits.append(f"{name}×{n:g}")
    return (kcal,p,c,f,hits) if hits else None

# ---------- AI ----------
class AIError(Exception): pass
AI_ON=lambda: bool(GEMINI_KEY or OPENAI_KEY)
_ctx=threading.local()
def time_left(): return getattr(_ctx,"deadline",time.monotonic()+45)-time.monotonic()

RULES=('逐項計算營養：先在心裡逐一估算每樣食物的熱量與蛋白質再加總，不可漏算任何一項，'
    '尤其肉類（帶皮雞腿肉每100g約190kcal蛋白質19g脂肪12g、雞胸117kcal蛋白質23g、板豆腐96kcal蛋白質10g、'
    '雞蛋每顆約75kcal蛋白質7g、熟飯每100g約150kcal、豆漿每100ml約35kcal蛋白質3.6g、燙青菜每100g約30kcal）。'
    '克數以標籤或使用者寫的為準（未註明生熟以熟重計）。加總後檢查 kcal 應約等於 蛋白質*4+碳水*4+脂肪*9。')
MEAL_JSON='"kcal":數字,"protein":克,"carb":克,"starch":澱粉克,"fat":克,"fiber":膳食纖維克,"confidence":"高/中/低","items":"食物清單含克數"'
DELTA_JSON='"items":"修改後的完整食物清單含克數","delta":{"kcal":增減數字,"protein":增減克,"carb":增減克,"fat":增減克}'
DELTA_RULE=('delta 只計算這次有改到的食物造成的差額：增加為正、減少或刪除為負，沒改到的食物一律不算、不可重新估算。'
    '例：地瓜葉 100g 增加 60g，只算多出的 60g，delta 約為 {"kcal":18,"protein":2,"carb":2.5,"fat":0.2}。')
PROMPT=('先判斷圖片類型：若是InBody身體組成報告，只回JSON {"type":"inbody","bmr":基礎代謝數字,"tdee":每日必須消耗量數字,"weight":體重或空,"muscle":骨骼肌或空,"fat_pct":體脂率或空}。'
    '若是運動App截圖（Apple健身/Nike Run/Keep等，含運動時間、距離、卡路里），只回JSON {"type":"exercise","kind":"項目","minutes":分鐘數字,"kcal":數字,"date":"YYYY-MM-DD或空"}。'
    '若圖中沒有食物也不是上述報告，只回JSON {"type":"other"}。否則'+RULES+'只回JSON: {'+MEAL_JSON+'}')

ROUTE=('你是LINE飲控機器人的訊息判讀器。使用者用日常口語說話，可能沒有標點、順序顛倒或有錯字。判斷他想做什麼，只回一個JSON物件，不要其他文字。\n'
 'intent 擇一：\n'
 '1. 記錄吃喝的東西（只列出食物和克數也算）：{"intent":"meal","date":"YYYY-MM-DD，沒提到則空",'+MEAL_JSON+'}。'+RULES+'\n'
 '2. 修改已記錄的餐點（例：剛剛那餐飯改半碗、再加一顆蛋到午餐）：{"intent":"edit_meal","meal_id":編號,'+DELTA_JSON+'}。從最近餐點挑出編號，沒指明就用最新一筆；items 中沒提到的食物與克數照抄。'+DELTA_RULE+'\n'
 '3. 刪除餐點：{"intent":"delete_meal","meal_ids":[編號]}\n'
 '4. 記錄做過的運動：{"intent":"exercise","kind":"項目","minutes":總分鐘數，沒說則0,"date":"YYYY-MM-DD或空"}\n'
 '5. 記錄體重：{"intent":"weight","weight":公斤,"date":"YYYY-MM-DD或空"}\n'
 '6. 修改個人資料：{"intent":"profile","fields":{只放有提到的 height,birth(YYYY-MM-DD),gender(男/女),muscle,fat_pct,goal(增肌/減脂/增肌減脂/維持),activity(低/中/高),level(初階/中階/進階),tdee,weight}}\n'
 '7. 查看資料或使用功能：{"intent":"query","what":"today今日進度/meals今日餐點/day某天紀錄/week週報/profile個人設定/exercise_list運動紀錄或刪除運動/workout運動建議/recipe食譜建議/recent最近吃過的餐點或想再記一次/undo復原剛才的刪除或修改/help使用說明","date":"what為day時填YYYY-MM-DD"}，what 只填英文代號。\n'
 '8. 問候、道謝，或問飲食健身問題（問「能不能吃」「某食物熱量多少」不算吃了）：{"intent":"chat","reply":"繁體中文簡短回答，120字內，不用markdown；不可宣稱已記錄或已修改任何資料"}\n'
 '9. 看不出意思：{"intent":"unclear"}\n')

def ai_call(prompt, images=()):
    """依序嘗試模型，整體時間受限於 LINE 回覆期限；全部失敗時丟 AIError。"""
    if GEMINI_KEY:
        parts=[{"text":prompt}]
        parts+=[{"inline_data":{"mime_type":"image/jpeg","data":x}} for x in images]
        for model in ("gemini-3.5-flash-lite","gemini-3.5-flash","gemini-flash-latest"):
            left=time_left()
            if left<4: break
            req=urllib.request.Request(
              f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}",
              data=json.dumps({"contents":[{"parts":parts}]}).encode(),headers={"Content-Type":"application/json"})
            try:
                out=json.load(urllib.request.urlopen(req,timeout=min(25,left-2)))
                return "".join(x.get("text","") for x in out["candidates"][0]["content"]["parts"])
            except Exception as e: log_err(f"AI {model}",e)
    elif OPENAI_KEY:
        content=[{"type":"text","text":prompt}]
        content+=[{"type":"image_url","image_url":{"url":f"data:image/jpeg;base64,{x}"}} for x in images]
        req=urllib.request.Request("https://api.openai.com/v1/chat/completions",
            data=json.dumps({"model":"gpt-4o-mini","messages":[{"role":"user","content":content}]}).encode(),
            headers={"Authorization":f"Bearer {OPENAI_KEY}","Content-Type":"application/json"})
        try: return json.load(urllib.request.urlopen(req,timeout=max(5,min(40,time_left()-2))))["choices"][0]["message"]["content"]
        except Exception as e: log_err("AI openai",e)
    raise AIError("AI unavailable")

def log_err(where, e):
    detail=""
    if hasattr(e,"read"):
        try: detail=e.read().decode()[:300]
        except Exception: pass
    print("ERR",where,type(e).__name__,e,detail,flush=True)

def ai_json(prompt, images=()):
    txt=ai_call(prompt,images)
    try:
        out=json.loads(txt[txt.index("{"):txt.rindex("}")+1])
        if isinstance(out,dict): return out
    except ValueError: pass
    print("ERR AI bad json",txt[:200],flush=True)
    raise AIError("AI returned invalid JSON")

def macro_gap(out):
    """三大營養素回推的熱量與 kcal 差多少；在合理誤差內回傳 0。"""
    d=out.get("delta") if isinstance(out.get("delta"),dict) else out
    if "protein" not in d or num(d.get("kcal"),None) is None: return 0
    kcal=num(d["kcal"]); gap=abs(num(d.get("protein"))*4+num(d.get("carb"))*4+num(d.get("fat"))*9-kcal)
    return gap if gap>max(30 if d is not out else 60,abs(kcal)*0.2) else 0

def ai_meal(prompt, images=()):
    """取得餐點估算；熱量與營養素對不上時請 AI 重算一次，取較吻合的結果。"""
    out=ai_json(prompt,images); gap=macro_gap(out)
    if not gap or time_left()<10: return out
    print(f"macro mismatch {gap:.0f} kcal, retry",flush=True)
    try: again=ai_json(prompt+f"\n\n你剛才回答：{json.dumps(out,ensure_ascii=False)}\n其中 蛋白質*4+碳水*4+脂肪*9 與 kcal 相差 {gap:.0f}，請重新逐項核對後，用相同JSON格式回答。",images)
    except AIError: again={}
    same=all(again.get(k)==out.get(k) for k in ("intent","type","meal_id")) and ("delta" in again)==("delta" in out)
    if same and num((again.get("delta") if isinstance(again.get("delta"),dict) else again).get("kcal"),None) is not None and macro_gap(again)<gap: out=again
    if macro_gap(out): out["confidence"]="低"   # 例如含酒精，或 AI 仍算不準
    return out

def apply_delta(old, out):
    """old 是 get_meal 的結果。只加減改到的部分，其餘維持原本數字。"""
    d=out.get("delta")
    if not isinstance(d,dict) or num(d.get("kcal"),None) is None or not out.get("items"): raise AIError("AI edit without delta")
    items=norm_meal({"kcal":0,"items":out["items"]})["items"]
    new=lambda i,k: max(0.0,round(old[i]+num(d.get(k)),1))
    return dict(kcal=new(1,"kcal"),protein=new(2,"protein"),carb=new(3,"carb"),fat=new(4,"fat"),items=items)

def llm_text(prompt):
    try: t=ai_call(prompt).strip()
    except AIError: return None
    t=re.sub(r"\*\*(.+?)\*\*",r"\1",t); return re.sub(r"^\s*[*#]+\s*","・",t,flags=re.M)

def norm_meal(est, fallback="餐點"):
    if num(est.get("kcal"),None) is None: raise AIError("AI meal without kcal")
    items=est.get("items") or fallback
    if isinstance(items,list): items="、".join(str(x.get("name",x)) if isinstance(x,dict) else str(x) for x in items)
    out={k:max(0.0,num(est.get(k))) for k in ("kcal","protein","carb","starch","fat","fiber")}
    out.update(items=str(items),confidence=str(est.get("confidence") or "中")); return out

def route(user, text):
    c=db(); rows=c.execute("SELECT id,day,note,kcal,p,c,f FROM meals WHERE user=? ORDER BY id DESC LIMIT 10",(user,)).fetchall(); c.close()
    k,p,_,_=today_totals(user); kt,pt,_,_=daily_targets(user)
    week="一二三四五六日"[date.today().weekday()]
    ctx=(f"今天是{date.today()}（星期{week}）。今日已吃{k:.0f}/{kt}kcal、蛋白質{p:.0f}/{pt}g。\n最近餐點（新到舊）：\n"
         +("\n".join(f"#{i} {d} {n[:300]}｜{kc:.0f}kcal 蛋白質{mp:.0f}g 碳水{mc:.0f}g 脂肪{mf:.0f}g" for i,d,n,kc,mp,mc,mf in rows) or "無"))
    return ai_meal(f"{ROUTE}\n{ctx}\n\n使用者訊息：\n{text}")

# ---------- LINE ----------
def line_post(path, body, timeout=30):
    req=urllib.request.Request("https://api.line.me/v2/bot/"+path,data=json.dumps(body).encode(),
        headers={"Authorization":f"Bearer {TOKEN}","Content-Type":"application/json"})
    urllib.request.urlopen(req,timeout=timeout)

def btn(label, data):
    return {"type":"action","action":{"type":"postback","label":label[:20],"data":data,"displayText":label}}

def reply(token, text, quick=None):
    msg={"type":"text","text":text[:4900]}
    if quick: msg["quickReply"]={"items":quick}
    line_post("message/reply",{"replyToken":token,"messages":[msg]})

def loading(user):
    try: line_post("chat/loading/start",{"chatId":user,"loadingSeconds":40},timeout=5)
    except Exception: pass

def download_image(mid):
    req=urllib.request.Request(f"https://api-data.line.me/v2/bot/message/{mid}/content",
        headers={"Authorization":f"Bearer {TOKEN}"})
    return base64.b64encode(urllib.request.urlopen(req,timeout=15).read()).decode()

# ---------- 暫存（重試、待確認） ----------
def set_pending(user, data):
    c=db(); c.execute("DELETE FROM pending WHERE user=?",(user,))
    c.execute("INSERT INTO pending(user,data) VALUES(?,?)",(user,json.dumps(data))); c.commit(); c.close()

def pop_pending(user, key):
    c=db(); row=c.execute("SELECT data FROM pending WHERE user=?",(user,)).fetchone()
    data=json.loads(row[0]) if row else {}
    if key in data: c.execute("DELETE FROM pending WHERE user=?",(user,)); c.commit()
    c.close(); return data.get(key)

def ai_failed(user, token, msg):
    set_pending(user,{"retry":msg})
    what="照片" if msg["type"]=="image" else "這則訊息"
    reply(token,f"⚠️ AI 現在忙碌中，{what}還沒處理、也沒有記錄。\n\n內容我先留著，過一下按「再試一次」就好，不用重打。",
          [btn("再試一次","retry:x"),btn("今日進度","cmd:今日")])

def advice(user):
    kcal,p,carb,fat = today_totals(user)
    if not load_profile(user):
        return f"📊 今日進度\n\n熱量：{kcal:.0f} kcal\n蛋白質：{p:.0f}g\n碳水：{carb:.0f}g\n脂肪：{fat:.0f}g\n\n還沒設定個人資料，傳「個人設定」看填寫方式，我就能算每日目標。"
    kt,pt,ct,ft=daily_targets(user); left=pt-p
    msg=(f"📊 今日進度\n\n熱量：{kcal:.0f} / {kt} kcal（"+(f"還差 {kt-kcal:.0f}" if kt>=kcal else f"超出 {kcal-kt:.0f}")+"）\n"
         f"蛋白質：{p:.0f} / {pt}g\n碳水：{carb:.0f} / {ct}g\n脂肪：{fat:.0f} / {ft}g\n\n")
    if left>0:
        msg+=f"還缺蛋白質 {left:.0f}g，建議補：\n・雞胸肉約 {round(left/31*100)}g\n・或蛋白粉 {max(1,round(left/24))} 份\n・或希臘優格 {max(1,round(left/17))} 杯"
    else: msg+="✅ 蛋白質已達標，讚！\n注意總熱量與水分。"
    return msg

# ---------- 餐點 ----------
def send_meal(user, token, mid, day, m, title, extra=None, quick=None):
    k,p,carb,fat=m["kcal"],m["protein"],m["carb"],m["fat"]
    try: reply_flex(token,f"{title} {m['items']} {k:.0f}kcal 蛋白質(Protein){p:.0f}g",
            meal_card(mid,m["items"],k,p,carb,fat,extra,today=(*today_totals(user),*daily_targets(user)),day=day),quick)
    except Exception as e:
        log_err("flex",e)
        reply(token,f"{title}{day_tag(day)}\n🍽 {m['items']} #{mid}\n{k:.0f} kcal 蛋白質 {p:.0f}g 碳水 {carb:.0f}g 脂肪 {fat:.0f}g\n\n"+advice(user),quick)

def add_meal(user, token, m, day, extra=True, photo=None):
    c=db(); cur=c.execute("INSERT INTO meals(user,day,kcal,p,c,f,note) VALUES(?,?,?,?,?,?,?)",
        (user,day,m["kcal"],m["protein"],m["carb"],m["fat"],m["items"])); mid=cur.lastrowid
    if photo: c.execute("INSERT INTO photos VALUES(?,?,?,?)",(user,photo,str(date.today()),mid))
    c.commit(); c.close()
    send_meal(user,token,mid,day,m,"已記錄",m if extra else None)

def get_meal(user, mid):
    c=db(); row=c.execute("SELECT day,kcal,p,c,f,note FROM meals WHERE id=? AND user=?",(int(mid),user)).fetchone(); c.close(); return row

def update_meal(user, token, mid, m, title="已修正", extra=True):
    """更新前先把舊內容放進 trash，可用「復原」還原。"""
    old=get_meal(user,mid)
    if not old: reply(token,f"找不到 #{mid} 這餐，傳「食譜」看今日編號。"); return
    c=db(); c.execute("INSERT INTO trash(user,data) VALUES(?,?)",(user,json.dumps({"edit":int(mid),"row":list(old)})))
    c.execute("UPDATE meals SET kcal=?,p=?,c=?,f=?,note=? WHERE id=? AND user=?",(m["kcal"],m["protein"],m["carb"],m["fat"],m["items"],int(mid),user)); c.commit(); c.close()
    send_meal(user,token,int(mid),old[0],m,f"{title} #{mid}",m if extra else None,[btn("復原","cmd:復原")])

def scale_meal(user, token, mid, f):
    row=get_meal(user,mid)
    if not row: reply(token,f"找不到 #{mid} 這餐，傳「食譜」看今日編號。"); return
    update_meal(user,token,mid,dict(kcal=row[1]*f,protein=row[2]*f,carb=row[3]*f,fat=row[4]*f,items=row[5]),"份量已調整",extra=False)

def repeat_meal(user, token, mid):
    row=get_meal(user,mid)
    if not row: reply(token,"找不到這筆餐點，可能已經刪除，或不是你的紀錄。"); return
    add_meal(user,token,dict(kcal=row[1],protein=row[2],carb=row[3],fat=row[4],items=row[5]),str(date.today()),extra=False)

def move_meal(user, token, mid, day):
    row=get_meal(user,mid)
    if not row: reply(token,"找不到這筆餐點，可能已經刪除，或不是你的紀錄。"); return
    try: day=str(parse_day(day))
    except FutureDate as e: reply(token,str(e)); return
    c=db(); c.execute("INSERT INTO trash(user,data) VALUES(?,?)",(user,json.dumps({"edit":int(mid),"row":list(row)})))
    c.execute("UPDATE meals SET day=? WHERE id=? AND user=?",(day,int(mid),user)); c.commit(); c.close()
    reply(token,f"📅 已把 #{mid} 從 {row[0]} 改到 {day}：\n{row[5][:80]}\n\n"+advice(user),[btn("復原","cmd:復原")])

def recent_meals(user, token):
    """最近吃過的不同餐點，按一下就能再記一次。"""
    c=db(); rows=c.execute("SELECT id,note,kcal FROM meals WHERE user=? ORDER BY id DESC LIMIT 60",(user,)).fetchall(); c.close()
    seen={}
    for i,note,k in rows: seen.setdefault(note,(i,k))
    top=list(seen.items())[:6]
    if not top: reply(token,"還沒有餐點紀錄，傳照片或文字我就幫你算。"); return
    reply(token,"🔁 最近吃過的，按編號就能再記一次：\n\n"+"\n".join(f"{n}. {note[:60]}（{k:.0f} kcal）" for n,(note,(i,k)) in enumerate(top,1)),
          [btn(f"再記 {n}",f"again:{i}") for n,(_,(i,_k)) in enumerate(top,1)])

def remove_meals(user, ids):
    ids=list(dict.fromkeys(int(i) for i in ids)); rows=[(i,*r) for i,r in ((i,get_meal(user,i)) for i in ids) if r]
    if rows:
        c=db(); c.execute("INSERT INTO trash(user,data) VALUES(?,?)",(user,json.dumps({"meals":[list(r) for r in rows]})))
        for i in ids: c.execute("DELETE FROM meals WHERE id=? AND user=?",(i,user))
        c.commit(); c.close()
    return [r[1:] for r in rows]

def reply_removed(user, token, rows):
    if not rows: reply(token,"找不到這筆餐點，可能已經刪除，或不是你的紀錄。"); return
    reply(token,f"已刪除 {len(rows)} 餐：\n"+"\n".join(f"・{r[5][:40]}" for r in rows)+"\n\n"+advice(user),[btn("復原","cmd:復原")])

def remove_today(user, token):
    c=db(); ids=[r[0] for r in c.execute("SELECT id FROM meals WHERE user=? AND day=?",(user,str(date.today()))).fetchall()]
    c.close()
    if not ids: reply(token,"今天沒有餐點可以刪除。"); return
    reply_removed(user,token,remove_meals(user,ids))

def undo(user, token):
    c=db(); row=c.execute("SELECT id,data FROM trash WHERE user=? ORDER BY id DESC LIMIT 1",(user,)).fetchone()
    if not row: c.close(); reply(token,"沒有可復原的紀錄。"); return
    d=json.loads(row[1])
    if isinstance(d,dict) and "edit" in d:
        r=d["row"]; c.execute("UPDATE meals SET day=?,kcal=?,p=?,c=?,f=?,note=? WHERE id=? AND user=?",(*r,d["edit"],user)); names=[r[5]]
    else:
        rows=d["meals"] if isinstance(d,dict) else [d]
        for r in rows:   # 用原編號還原，舊卡片的按鈕仍然有效；上一版的單筆格式沒有編號
            if len(r)==7: c.execute("INSERT INTO meals(user,id,day,kcal,p,c,f,note) VALUES(?,?,?,?,?,?,?,?)",(user,*r))
            else: c.execute("INSERT INTO meals(user,day,kcal,p,c,f,note) VALUES(?,?,?,?,?,?,?)",(user,*r))
        names=[r[-1] for r in rows]
    c.execute("DELETE FROM trash WHERE id=?",(row[0],)); c.commit(); c.close()
    reply(token,"已復原：\n"+"\n".join(f"・{n[:60]}" for n in names)+"\n\n"+advice(user))

# ---------- 運動、體重 ----------
def parse_minutes(s):
    """「1.5小時」「1個半小時」「1小時20分」「30分」-> (分鐘, 去掉時間後的文字)"""
    total=0.0; rest=s
    m=re.search(r"(\d+(?:\.\d+)?|半)\s*個?\s*(半)?\s*(?:小時|hr|h(?![a-z]))\s*(半)?",s,re.I)
    if m:
        total+=(0.5 if m.group(1)=="半" else float(m.group(1)))*60+(30 if m.group(2) or m.group(3) else 0)
        rest=rest.replace(m.group(),"",1)
    m=re.search(r"(\d+(?:\.\d+)?)\s*(?:分鐘|分|min)",rest,re.I)
    if m: total+=float(m.group(1)); rest=rest.replace(m.group(),"",1)
    return total,rest.strip(" ，,、")

def add_exercise(user, token, kind, minutes, day, kcal=0, title="已記錄運動"):
    if minutes<=0: reply(token,f"「{kind}」做了多久呢？\n例如傳：{kind} 30分鐘"); return
    c=db(); eid=c.execute("INSERT INTO exercise(user,day,kind,minutes) VALUES(?,?,?,?)",(user,day,kind,minutes)).lastrowid; c.commit(); c.close()
    reply(token,f"🏃 {title}\n\n日期：{day}\n項目：{kind}\n時間：{minutes:.0f} 分鐘"+(f"\n消耗：{kcal:.0f} kcal" if kcal else ""),
          [btn("刪除這筆",f"delex:{eid}"),btn("看週報","cmd:週報")])

def add_weight(user, token, w, day):
    if not RANGES["weight"][1]<=w<=RANGES["weight"][2]: reply(token,f"體重 {w:g} kg 看起來不合理，請確認後再傳一次。"); return
    c=db(); c.execute("INSERT INTO weights VALUES(?,?,?,?,?)",(user,day,w,None,None)); c.commit()
    rows=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 7",(user,)).fetchall(); c.close()
    if day>=rows[0][0]: save_profile(user,{"weight":w})   # 補登舊資料時不覆蓋目前體重
    reply(token,"⚖ 體重紀錄\n\n"+"\n".join(f"{d}：{x:g}kg" for d,x in rows)+"\n\n"+goal_line(user),[btn("刪除最近一筆","cmd:刪體重")])

def apply_profile(user, token, raw):
    ok,bad=clean_profile(raw)
    if bad: reply(token,f"{'、'.join(bad)} 看起來不合理，這次先不更新，請確認後再傳一次。"); return
    if not ok: handle_command(user,token,"個人設定"); return
    old=load_profile(user)
    for k,v in (("goal","增肌"),("level","初階"),("activity","中")):
        if k not in old: ok.setdefault(k,v)
    save_profile(user,ok)
    reply(token,"✅ 個人資料已更新\n\n"+"\n".join(f"{LABELS[k]}：{v}" for k,v in ok.items())+"\n\n"+goal_line(user),[btn("查看全部設定","cmd:個人設定")])

# ---------- 訊息處理 ----------
def handle_postback(ev, user, token, group=False):
    act,_,arg=ev["postback"]["data"].partition(":")
    if act=="cmd": handle_command(user,token,arg)
    elif act in ("retry","asmeal","forceimg"):
        msg=pop_pending(user,"retry")
        if not msg: reply(token,"這則已經處理過了，請直接傳新的訊息。"); return
        loading(user)
        if msg["type"]=="image": handle_image(user,token,msg["ids"],force=act=="forceimg" or msg.get("force",False),group=group)
        else: handle_text(user,token,msg["text"],force_meal=act=="asmeal" or msg.get("force",False))
    elif act=="setprofile":
        raw=pop_pending(user,"profile")
        if raw: apply_profile(user,token,raw)
        else: reply(token,"這次的修改已經過期，請再說一次要改什麼。")
    elif act=="newmeal":
        meal=pop_pending(user,"meal")
        if meal: add_meal(user,token,meal["m"],str(date.today()),photo=meal["h"])
        else: reply(token,"這則已經處理過了，請直接傳新的照片。")
    elif act=="cancel": reply(token,"好，沒有做任何更動。")
    elif act=="delids": reply_removed(user,token,remove_meals(user,[int(x) for x in arg.split(",")]))
    elif act=="delete": reply_removed(user,token,remove_meals(user,[int(arg)]))
    elif act=="deleteall": remove_today(user,token)
    elif act=="scale":
        mid,_,f=arg.partition(":"); scale_meal(user,token,mid,float(f))
    elif act=="again": repeat_meal(user,token,arg)
    elif act=="moveday": move_meal(user,token,arg,(ev["postback"].get("params") or {}).get("date",""))
    elif act=="delex":
        c=db(); row=c.execute("SELECT kind,minutes FROM exercise WHERE id=? AND user=?",(int(arg),user)).fetchone()
        c.execute("DELETE FROM exercise WHERE id=? AND user=?",(int(arg),user)); c.commit(); c.close()
        reply(token,f"已刪除運動紀錄：{row[0]} {row[1]:.0f}分鐘" if row else "找不到這筆運動，可能已經刪除，或不是你的紀錄。")
    elif act=="edit":
        row=get_meal(user,arg)
        if not row: reply(token,"找不到這筆餐點，可能已經刪除，或不是你的紀錄。"); return
        reply(token,f"✏️ 要怎麼改 #{arg}？\n\n手機會自動帶入原本的內容，改好送出就行。也可以直接說：\n・#{arg} 飯改半碗\n・#{arg} 豆漿刪掉\n\n目前是：\n{row[5]}"+("\n\n（在群組裡用說的，記得 @ 我）" if group else ""))
    else: reply(token,"這個按鈕已經失效，請傳「選單」重新開始。")

MAX_PHOTOS=10
def handle_image(user, token, ids, force=False, group=False):
    """ids 可以是同一本相簿的多張照片，合併成一餐估算。"""
    if not AI_ON(): reply(token,"收到照片了！目前沒設定影像辨識金鑰，請補一句文字（例：雞胸1份 白飯1碗），我馬上算。"); return
    if len(ids)>MAX_PHOTOS: reply(token,f"一次最多處理 {MAX_PHOTOS} 張照片，這次有 {len(ids)} 張，還沒有記錄。請分批再傳。"); return
    keep={"type":"image","ids":ids,"force":force}
    try:
        with ThreadPoolExecutor(5) as ex: imgs=list(ex.map(download_image,ids))
    except Exception as e:
        log_err("image download",e); set_pending(user,{"retry":keep}); reply(token,"照片下載失敗，還沒有記錄。",[btn("再試一次","retry:x")]); return
    h=hashlib.sha256("".join(sorted(hashlib.sha256(i.encode()).hexdigest() for i in imgs)).encode()).hexdigest()[:16]; today=str(date.today())
    c=db(); dup=[r[0] for r in c.execute("SELECT meal_id FROM photos WHERE user=? AND h=? AND day=?",(user,h,today)).fetchall()]; c.close()
    dup=next((i for i in dup if get_meal(user,i)),None)   # 餐點已刪除就不算重複
    if dup and not force:
        set_pending(user,{"retry":keep})
        reply(token,f"這張照片今天已經記成 #{dup}，先不重複記錄。",[btn("還是要再記一次","forceimg:x"),btn("不用","cancel:x")]); return
    many=(f"共有 {len(imgs)} 張照片，是同一次傳來的相簿：不同的食物要全部加總；同一份食物的不同角度只能算一次。整本相簿只回一個JSON，若有食物就以食物為主。" if len(imgs)>1 else "")
    try:
        est=ai_meal(PROMPT+many+"估算照片中餐點",imgs); kind=est.get("type")
        meal=norm_meal(est,"照片餐點") if kind not in ("inbody","exercise","other") else None
    except AIError: ai_failed(user,token,keep); return
    if kind=="other":
        if group: return   # 群組裡的生活照不打擾
        reply(token,"這張照片我看不出食物。可以換個角度再拍，或直接用文字告訴我吃了什麼。"); return
    if kind=="inbody":
        ok,_=clean_profile({k:est.get(k) for k in ("bmr","tdee","weight","muscle","fat_pct")})
        if not ok: reply(token,"這張 InBody 的數字我讀不清楚，請拍近一點再傳一次。"); return
        save_profile(user,ok)
        reply(token,"📋 InBody 已更新\n\n"+"\n".join(f"{LABELS[k]}：{v:g}" for k,v in ok.items())+"\n\n"+goal_line(user)+"\n\n調整配比：傳「配比 蛋白30 碳水45 脂肪25」"); return
    if kind=="exercise":
        try: day=ai_day(est.get("date"))
        except FutureDate: day=today
        add_exercise(user,token,str(est.get("kind") or "運動"),num(est.get("minutes")),day,num(est.get("kcal")),"已從截圖記錄運動"); return
    c=db(); last=c.execute("SELECT id,note,kcal FROM meals WHERE user=? AND day=? ORDER BY id DESC LIMIT 1",(user,today)).fetchone(); c.close()
    if last and not force:
        keys=["豆腐","蛋","雞","飯","青菜","牛肉","豬肉","魚","蝦","麵","地瓜","優格","豆漿","牛奶"]
        overlap=sum(1 for k in keys if k in meal["items"] and k in (last[1] or ""))
        if overlap>=3 and abs(meal["kcal"]-last[2])<=max(120,last[2]*0.3):
            set_pending(user,{"meal":{"m":meal,"h":h}})
            reply(token,f"這張看起來和剛才那餐很像，先不記錄：\n#{last[0]} {last[1]}\n\n如果是另外一餐，按「是新的一餐」。",[btn("是新的一餐","newmeal:x"),btn("是同一餐","cancel:x")]); return
    add_meal(user,token,meal,today,photo=h)

def handle_text(user, token, text, force_meal=False):
    """先比對固定用語（不花 AI），其餘交給 AI 判斷意圖。"""
    text=text.strip()
    if not text: handle_command(user,token,"選單"); return
    if not force_meal and handle_command(user,token,text): return
    original=text; forced_day=None
    dm=DATE_PREFIX.match(text)
    if dm:
        try: forced_day=str(parse_day(dm.group(1)))
        except FutureDate as e: reply(token,str(e)); return
        except ValueError: pass   # 不是日期，整句交給後面判斷
        else: text=dm.group(2)
    if not AI_ON():
        r=estimate_text(text)
        if not r: reply(token,"我認不出這餐，換個寫法試試（例：雞胸1份 白飯1碗）。傳「選單」可看所有功能。"); return
        add_meal(user,token,dict(kcal=r[0],protein=r[1],carb=r[2],fat=r[3],items="、".join(r[4])),forced_day or str(date.today()),extra=False); return
    try:
        out=route(user,original+("\n（使用者已確認這是要記錄的餐點，intent 必須是 meal）" if force_meal else ""))
        run_intent(user,token,original,out,forced_day)
    except AIError: ai_failed(user,token,{"type":"text","text":original,"force":force_meal})
    except FutureDate as e: reply(token,str(e))

QUERIES={"today":"今日","meals":"食譜","week":"週報","profile":"個人設定","exercise_list":"運動清單","workout":"運動","recipe":"建議食譜","recent":"最近吃過","undo":"復原","help":"幫助"}
def run_intent(user, token, text, out, forced_day=None):
    it=out.get("intent")
    day=lambda: forced_day or ai_day(out.get("date"))
    if it=="meal": add_meal(user,token,norm_meal(out,text),day())
    elif it=="edit_meal":
        mid=int(num(out.get("meal_id"))); old=get_meal(user,mid)
        if old: update_meal(user,token,mid,apply_delta(old,out),extra=False)
        else: reply(token,"我找不到你要改的那一餐，傳「食譜」可以看今天的餐點。",[btn("看今日餐點","cmd:食譜")])
    elif it=="delete_meal":
        ids=out.get("meal_ids"); ids=ids if isinstance(ids,list) else [ids]
        found=[(int(num(i)),get_meal(user,int(num(i)))) for i in ids[:20]]; found=[(i,r) for i,r in found if r]
        if not found: reply(token,"我找不到你要刪的那一餐，傳「食譜」可以看今天的餐點。",[btn("看今日餐點","cmd:食譜")]); return
        reply(token,"要刪除這些餐點嗎？\n"+"\n".join(f"#{i} {r[0][5:]} {r[5][:40]}" for i,r in found),
              [btn("確認刪除","delids:"+",".join(str(i) for i,_ in found)),btn("取消","cancel:x")])
    elif it=="exercise": add_exercise(user,token,str(out.get("kind") or "運動"),num(out.get("minutes")),day())
    elif it=="weight": add_weight(user,token,num(out.get("weight")),day())
    elif it=="profile":
        ok,bad=clean_profile(out.get("fields") if isinstance(out.get("fields"),dict) else {}); ok.pop("macro",None)
        if bad: reply(token,f"{'、'.join(bad)} 看起來不合理，請確認後再說一次。"); return
        if not ok: handle_command(user,token,"個人設定"); return
        old=load_profile(user); set_pending(user,{"profile":ok})
        reply(token,"要這樣更新個人資料嗎？\n\n"+"\n".join(f"{LABELS[k]}：{old.get(k,'未設定')} → {v}" for k,v in ok.items()),[btn("確認更新","setprofile:x"),btn("取消","cancel:x")])
    elif it=="query" and out.get("what")=="day": reply(token,day_report(user,day()))
    elif it=="query" and out.get("what") in QUERIES: handle_command(user,token,QUERIES[out["what"]])
    elif it=="chat" and out.get("reply"): reply(token,str(out["reply"])[:1000])
    else:
        set_pending(user,{"retry":{"type":"text","text":text}})
        reply(token,"我不太確定你的意思，這句是要做什麼呢？",[btn("記成餐點","asmeal:x"),btn("今日進度","cmd:今日"),btn("使用說明","cmd:幫助")])

SYNONYMS={"再吃一次":"最近吃過","最近餐點":"最近吃過","常吃":"最近吃過","今日進度":"今日","今天進度":"今日","今天":"今日","進度":"今日","食譜查詢":"食譜","每日食譜":"食譜","今日食譜":"食譜","今日餐點":"食譜",
    "運動建議":"運動","今日運動":"運動","食譜建議":"建議食譜","本週週報":"週報","設定":"個人設定","menu":"選單","功能":"選單",
    "help":"幫助","指令":"幫助","說明":"幫助","使用說明":"幫助","怎麼用":"幫助","還原":"復原","undo":"復原","刪除體重":"刪體重","清除去重":"重新計算",
    "全部刪除":"全數刪除","清空今日":"全數刪除","查運動":"運動清單","運動紀錄":"運動清單","運動紀錄查詢":"運動清單"}
def handle_command(user, token, text):
    """固定用語。有處理回傳 True；False 代表交給 AI 判斷。"""
    key=re.sub(r"[\s。.!！?？~～]+$","",text.strip()).lower(); key=SYNONYMS.get(key,key)
    if key=="今日": reply(token,advice(user)); return True
    if text.lower().startswith("inbody"): apply_profile(user,token,parse_profile_text(text)); return True
    if key=="個人設定":
        ib=load_profile(user); c=db()
        w=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 3",(user,)).fetchall(); c.close()
        g=lambda k,u="": f"{ib[k]}{u}" if k in ib else "未設定"
        reply(token,"⚙ 個人設定\n\n"
          f"性別：{g('gender')}\n身高：{g('height',' cm')}\n生日：{g('birth')}\n\n"
          f"體重：{g('weight',' kg')}\n骨骼肌：{g('muscle',' kg')}\n體脂：{g('fat_pct',' %')}\n\n"
          f"目標：{g('goal')}\n訓練量：{ib.get('activity','中')}\n運動難度：{ib.get('level','初階')}\n\n"
          +("近期體重\n"+"\n".join(f"・{d}　{x:g} kg" for d,x in w)+"\n\n" if w else "")
          +"【修改方式】\n只說要改的就好，其他會保留，例如：\n・體脂改成 24\n・目標改增肌減脂，訓練量高\n\n第一次設定可以一次傳完：\ninbody 體重50 身高160 生日1997/12/3 骨骼肌19 體脂25 目標增肌減脂 女生 訓練量中"); return True
    m=re.fullmatch(r"難度\s*(初階|中階|進階)",key)
    if m: save_profile(user,{"level":m.group(1)}); reply(token,f"運動難度已設為{m.group(1)}，之後「運動」建議會依此調整。"); return True
    m=re.match(r"配比\s*蛋白質?\s*(\d+)%?\s*碳水\s*(\d+)%?\s*脂肪\s*(\d+)",text)
    if m:
        pr,cr,fr=map(int,m.groups())
        if pr+cr+fr!=100: reply(token,f"三者加總要等於100%（目前{pr+cr+fr}%）。"); return True
        save_profile(user,{"macro":[pr,cr,fr]}); kt,pt,ct,ft=daily_targets(user)
        reply(token,f"✅ 營養配比已設定\n\n蛋白質 {pr}%：{pt}g\n碳水 {cr}%：{ct}g\n脂肪 {fr}%：{ft}g\n每日熱量：{kt} kcal"); return True
    m=re.fullmatch(r"tdee\s*(\d+)?",key)
    if m:
        if m.group(1)=="0": save_profile(user,{},remove=("tdee",)); reply(token,"已恢復自動估算。\n\n"+goal_line(user)); return True
        if m.group(1):
            ok,bad=clean_profile({"tdee":m.group(1)})
            if bad: reply(token,"TDEE 請填 800 到 6000 之間的數字。"); return True
            save_profile(user,ok)
        kt,pt,ct,ft=daily_targets(user)
        warn="\n\n⚠️ 這個熱量低於基礎代謝附近，長期可能掉肌肉、影響荷爾蒙與訓練表現，建議至少 BMR×1.2 以上。" if kt<1400 else ""
        reply(token,f"🔥 TDEE 與每日目標\n\n每日熱量目標：{kt} kcal"+("（手動設定或 InBody）" if load_profile(user).get("tdee") else "（依個人資料估算，減脂目標已扣100）")+
              f"\n蛋白質：{pt}g\n碳水：{ct}g\n脂肪：{ft}g{warn}\n\n手動設定：傳「TDEE 1800」\n恢復自動：傳「TDEE 0」"); return True
    if key=="幫助":
        reply(token,"📖 使用說明\n\n不用背指令，像平常聊天一樣說就可以。\n\n【記錄】\n・傳餐點照片\n・燙地瓜葉100g 雞胸105克 飯半碗\n・昨天晚餐吃了牛肉麵\n・最近吃過（按一下再記一次）\n・跑步30分鐘\n・體重 50.5\n\n【修正】\n・剛剛那餐飯改半碗\n・剛剛那餐刪掉\n・復原\n\n【查詢】\n・今天還差多少蛋白質\n・看一下週報\n・12/22 吃了什麼\n\n【設定】\n・體脂改成 24\n・配比 蛋白30 碳水45 脂肪25\n・TDEE 1800\n\n其他功能可以按下方選單。"); return True
    m=re.match(r"(?:改|修改|加|刪項目|移除項目)?\s*#(\d+)\s*(\D.*)",text,re.S)
    if m:
        old=get_meal(user,m.group(1))
        if not old: reply(token,f"找不到 #{m.group(1)} 這餐，傳「食譜」看今日編號。"); return True
        if not AI_ON(): reply(token,"目前沒設定 AI 金鑰，無法修正內容；可以刪除後重新記錄。"); return True
        full=re.match(r"改成\s*[:：]\s*(.+)",m.group(2),re.S)   # 卡片「修正」帶入的完整清單，直接取代原內容
        try:
            if full: est=norm_meal(ai_meal(f"{RULES}\n這餐的完整內容：{full.group(1)}。只計算這裡列出的項目。只回JSON: {{{MEAL_JSON}}}"),old[5])
            else: est=apply_delta(old,ai_meal(f"{RULES}\n原餐點：{old[5]}。原本數值：{old[1]:.0f}kcal 蛋白質{old[2]:.0f}g 碳水{old[3]:.0f}g 脂肪{old[4]:.0f}g。使用者修正：{text}。"
                f"items 中沒提到的食物與克數照抄。{DELTA_RULE}只回JSON: {{{DELTA_JSON}}}"))
        except AIError: ai_failed(user,token,{"type":"text","text":text}); return True
        update_meal(user,token,m.group(1),est,extra=bool(full)); return True
    m=re.fullmatch(r"份量\s*#?(\d+)\s+(\d+)\s*%",key)
    if m: scale_meal(user,token,m.group(1),int(m.group(2))/100); return True
    if key=="最近吃過": recent_meals(user,token); return True
    if key=="復原": undo(user,token); return True
    if key=="刪體重":
        c=db(); rows=c.execute("SELECT day,weight FROM weights WHERE user=? ORDER BY day DESC LIMIT 2",(user,)).fetchall()
        if rows: c.execute("DELETE FROM weights WHERE user=? AND day=? AND weight=?",(user,*rows[0])); c.commit()
        c.close()
        if len(rows)>1: save_profile(user,{"weight":rows[1][1]})
        reply(token,f"已刪除最近一筆體重紀錄：{rows[0][0]} {rows[0][1]:g}kg\n\n{goal_line(user)}" if rows else "沒有體重紀錄。"); return True
    if key=="重新計算":
        c=db(); c.execute("DELETE FROM photos WHERE user=?",(user,)); c.commit(); c.close()
        reply(token,"已清除照片去重紀錄，同一張照片可以重新傳了。"); return True
    if key=="全數刪除": remove_today(user,token); return True
    m=re.fullmatch(r"(?:刪|刪除)\s*((?:#?\d+[\s,，、]*)+)",key)
    if m: reply_removed(user,token,remove_meals(user,[int(x) for x in re.findall(r"\d+",m.group(1))])); return True
    if key=="選單":
        reply(token,"📋 想做什麼？直接說，或按下方按鈕。\n\n記餐點：傳照片，或直接打吃了什麼",
              [btn("今日進度","cmd:今日"),btn("今日餐點","cmd:食譜"),btn("最近吃過","cmd:最近吃過"),btn("週報","cmd:週報"),btn("建議食譜","cmd:建議食譜"),btn("運動建議","cmd:運動"),btn("運動清單","cmd:運動清單"),btn("個人設定","cmd:個人設定"),btn("使用說明","cmd:幫助")]); return True
    if key=="食譜":
        c=db(); rows=c.execute("SELECT id,note,kcal,p FROM meals WHERE user=? AND day=? ORDER BY id",(user,str(date.today()))).fetchall(); c.close()
        if not rows: reply(token,"今天還沒有餐點紀錄，傳照片或文字我就幫你算。",[btn("最近吃過","cmd:最近吃過")]); return True
        contents=[{"type":"text","text":f"📅 {date.today()} 食譜","weight":"bold","size":"lg"}]
        for i,note,k,p in rows:
            contents.append({"type":"box","layout":"vertical","spacing":"xs","contents":[
              {"type":"text","text":f"#{i} {note[:40]}","size":"sm","wrap":True},
              {"type":"text","text":f"{k:.0f} kcal｜蛋白質 {p:.0f}g","size":"xs","color":"#888888"},
              {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":f"刪除 #{i}","data":f"delete:{i}","displayText":f"刪除 #{i}"}}]})
        contents.append({"type":"button","style":"primary","color":"#DC2626","action":{"type":"postback","label":"刪除今日全部","data":"deleteall:today","displayText":"刪除今日全部"}})
        try: reply_flex(token,"今日食譜",{"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":contents}})
        except Exception as e: log_err("flex",e); reply(token,day_report(user,str(date.today())))
        return True
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}|昨天|前天",key):
        try: reply(token,day_report(user,str(parse_day(key))))
        except FutureDate as e: reply(token,str(e))
        except ValueError: reply(token,f"「{key}」不是正確的日期，例如可以傳 12/22。")
        return True
    if key=="週報": reply(token,week_report(user)); return True
    m=re.fullmatch(r"體重\s*[:：是為]?\s*(\d+(?:\.\d+)?)\s*(?:kg|公斤)?",key)
    if m: add_weight(user,token,float(m.group(1)),str(date.today())); return True
    m=re.match(r"改運動\s*#?(\d+)\s+(.+)",text)
    if m:
        minutes,kind=parse_minutes(m.group(2)); eid=int(m.group(1)); c=db()
        row=c.execute("SELECT kind,minutes FROM exercise WHERE id=? AND user=?",(eid,user)).fetchone()
        if row: c.execute("UPDATE exercise SET kind=?,minutes=? WHERE id=? AND user=?",(kind or row[0],minutes or row[1],eid,user)); c.commit()
        c.close(); reply(token,f"已修改運動紀錄 #{eid}：{kind or row[0]} {minutes or row[1]:.0f}分鐘" if row else f"找不到運動 #{eid}，傳「運動清單」查看編號。"); return True
    if key=="運動清單":
        c=db(); rows=c.execute("SELECT id,day,kind,minutes FROM exercise WHERE user=? ORDER BY day DESC,id DESC LIMIT 10",(user,)).fetchall(); c.close()
        if not rows: reply(token,"還沒有運動紀錄。直接說「跑步30分鐘」就可以記錄。"); return True
        contents=[{"type":"text","text":"🏃 近期運動紀錄","weight":"bold","size":"lg"}]
        for i,d,k,mn in rows:
            contents.append({"type":"box","layout":"vertical","spacing":"xs","contents":[
              {"type":"text","text":f"#{i} {d[5:]} {k} {mn:.0f}分鐘","size":"sm","wrap":True},
              {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":f"刪除 #{i}","data":f"delex:{i}","displayText":f"刪除運動 #{i}"}}]})
        try: reply_flex(token,"運動紀錄",{"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":contents}})
        except Exception as e: log_err("flex",e); reply(token,"\n".join(f"#{i} {d} {k} {mn:.0f}分鐘" for i,d,k,mn in rows))
        return True
    m=re.match(r"(?:運動紀錄|紀錄運動)\s*(.+)",text,re.S)
    if m:
        rest=m.group(1); day=date.today(); dm=re.search(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}|昨天|前天",rest)
        if dm:
            try: day=parse_day(dm.group())
            except FutureDate as e: reply(token,str(e)); return True
            except ValueError: reply(token,f"「{dm.group()}」不是正確的日期，例如可以傳 12/22。"); return True
            rest=rest.replace(dm.group(),"",1)
        minutes,kind=parse_minutes(rest); add_exercise(user,token,kind or "運動",minutes,str(day)); return True
    if key=="運動":
        c=db(); ex=c.execute("SELECT day,kind,minutes FROM exercise WHERE user=? ORDER BY day DESC LIMIT 7",(user,)).fetchall(); c.close()
        ib=load_profile(user); kcal,p,carb,fat=today_totals(user); kt,pt,ct,ft=daily_targets(user)
        prompt=(f"你是健身教練。使用者{ib.get('gender','')} {ib.get('weight','')}kg 骨骼肌{ib.get('muscle','')}kg 體脂{ib.get('fat_pct','')}%，"
                f"目標{ib.get('goal','增肌減脂')}，訓練量{ib.get('activity','中')}，難度{ib.get('level','初階')}。"
                f"近期運動紀錄：{ex or '無'}。今日蛋白質已吃{p:.0f}/{pt}g。"
                f"今天{date.today()}。依紀錄判斷今天該練什麼、哪個部位較少練需加強，給今日課表：暖身、4-5個動作含組數次數、休息、有氧建議、蛋白質提醒。"
                "繁體中文，不要開場白不要自我介紹，全文600字內。格式：🏋今日重點一句空行，【暖身】【課表】【有氧】【蛋白質】分段，動作一行一個含組數，段落間空行，禁用markdown符號如*或#。最後一句疼痛就停，附圖鑑連結 https://drchangray.com/strength-atlas")
        reply(token,llm_text(prompt) or workout(user)); return True
    if key in ("有氧","重訓"): reply(token,workout(user,key)); return True
    if key=="建議食譜":
        c=db(); recent=c.execute("SELECT note FROM meals WHERE user=? ORDER BY id DESC LIMIT 10",(user,)).fetchall(); c.close()
        ib=load_profile(user); kcal,p,carb,fat=today_totals(user); kt,pt,ct,ft=daily_targets(user)
        prompt=(f"你是營養師。使用者目標{ib.get('goal','增肌減脂')}，今日已吃{kcal:.0f}kcal蛋白質{p:.0f}g，"
                f"目標{kt}kcal蛋白質{pt}g，還差熱量{max(kt-kcal,0):.0f}kcal、蛋白質{max(pt-p,0):.0f}g。"
                f"近期常吃：{'、'.join(r[0][:20] for r in recent) or '無紀錄'}。"
                f"今天日期{date.today()}，依日期變化菜色不要每天一樣。給3道補足缺口的食譜建議，"
                "優先用使用者常吃的食材類型、變化烹調方式。每道含名稱、食材克數、蛋白質與熱量估算、1句做法。"
                "繁體中文，不要開場白不要自我介紹，全文600字內。格式：🍳標題空行，每道用【菜名】開頭，食材、營養、做法各一行，段落間空行，禁用markdown符號如*或#。")
        reply(token,(llm_text(prompt) or "🍳 補蛋白建議\n\n・雞胸 150g＋毛豆 100g\n　蛋白質約 50g")+"\n\n"+advice(user)); return True
    return False

def week_report(user):
    since=str(date.today()-timedelta(days=6)); c=db()
    rows=c.execute("SELECT day,SUM(kcal),SUM(p) FROM meals WHERE user=? AND day>=? GROUP BY day ORDER BY day",(user,since)).fetchall()
    ex=c.execute("SELECT day,kind,minutes FROM exercise WHERE user=? AND day>=? ORDER BY day",(user,since)).fetchall(); c.close()
    if not rows and not ex: return "近7天沒有紀錄"
    exmap={}
    for d,k,mn in ex: exmap.setdefault(d,[]).append(f"{k}{mn:.0f}分")
    mealmap={r[0]:(r[1],r[2]) for r in rows}
    lines=["📊 近 7 天週報\n"]
    for d in sorted(set(mealmap)|set(exmap)):
        k,p=mealmap.get(d,(0,0))
        lines.append(f"{d[5:]}\n　熱量 {k:.0f} kcal｜蛋白質 {p:.0f}g\n　運動 {'、'.join(exmap.get(d,['無']))}\n")
    total_min=sum(mn for _,_,mn in ex); ex_days=len(exmap)
    avg_p=sum(r[2] for r in rows)/max(len(rows),1)
    lines.append(f"【本週彙總】\n運動 {ex_days} 天共 {total_min:.0f} 分鐘\n平均蛋白質 {avg_p:.0f}g/天\n")
    if ex_days<3: lines.append("建議：運動天數偏少，先以每週3天、每次30分鐘為目標。")
    elif total_min>=150: lines.append("建議：運動量達標（每週150分鐘），注意蛋白質與休息。")
    else: lines.append("建議：運動習慣不錯，再拉長每次時間往每週150分鐘靠近。")
    return "\n".join(lines)

def strip_mentions(msg):
    """依 LINE 提供的位置移除 @名稱（名稱含空格也正確；位置以 UTF-16 計）。"""
    ms=(msg.get("mention") or {}).get("mentionees",[]); text=msg["text"]
    if not ms: return re.sub(r"@\S+","",text).strip()
    raw=text.encode("utf-16-le")
    for m in sorted(ms,key=lambda x:-x["index"]):
        raw=raw[:m["index"]*2]+raw[(m["index"]+m["length"])*2:]
    return raw.decode("utf-16-le").strip()

def handle(ev):
    kind=ev.get("type"); token=ev.get("replyToken")
    if not token: return
    src=ev.get("source",{}); user=src.get("userId")
    if kind=="join": reply(token,"大家好，我是飲控營養機器人！\n\n・記餐點：@我 雞胸150g 飯半碗\n・記照片：回覆那張照片並 @我\n・已經用過我的人，直接傳餐點照片就會記錄\n\n每個人的紀錄分開計算。個人設定建議加我好友私訊填寫。"); return
    if not user:
        if kind=="postback" or (ev.get("message",{}).get("mention")): reply(token,"我讀不到你的 LINE 身分，沒辦法分開記錄。請先加我好友再試一次。")
        return
    if kind=="postback": handle_postback(ev,user,token,src.get("type") in ("group","room")); return
    if kind=="follow":
        reply(token,"歡迎使用凱蒂斯飲控營養！\n\n先完成個人設定，我才能算你的每日目標。把數字換成你的，傳一句就可以：\ninbody 體重50 身高160 生日1997/12/3 骨骼肌19 體脂25 目標增肌減脂 女生 訓練量中\n\n（目標可選增肌/減脂/增肌減脂/維持，訓練量低/中/高）\n\n之後傳餐點照片，或直接打吃了什麼就會記錄，不用背指令。"); return
    if kind!="message": return
    msg=ev["message"]; group=src.get("type") in ("group","room")
    # 群組：文字要 @ 機器人；照片只處理用過機器人的人，或被 @ 引用的照片；其他類型不打擾
    if msg["type"]=="text":
        text=strip_mentions(msg)
        if group and not any(m.get("isSelf") for m in (msg.get("mention") or {}).get("mentionees",[])):
            m=re.match(r"#(\d+)\s*改成\s*[:：]",text)   # 卡片「修正」帶入的文字沒有 @，是自己的餐點就接受
            if not (m and get_meal(user,m.group(1))): return
        if not group: loading(user)
        quoted=msg.get("quotedMessageId")
        if group and quoted and (quoted in _group_photos or re.fullmatch(r"(?:請?幫?我?)?(?:記錄?|算|估)?(?:這|那)?(?:張|餐|個)?(?:照片|圖)?(?:一下)?",text)):
            handle_image(user,token,_group_photos.get(quoted,[quoted])); return
        handle_text(user,token,text)
    elif msg["type"]=="image":
        ids=msg.get("ids") or [msg["id"]]
        if group:
            for i in ids: _group_photos[i]=ids
            while len(_group_photos)>500: _group_photos.pop(next(iter(_group_photos)),None)
            if not is_member(user): return
        else: loading(user)
        handle_image(user,token,ids,group=group)
    elif not group: reply(token,"我目前看得懂文字和照片。直接告訴我吃了什麼，或拍張照給我就可以。")

_group_photos={}   # 群組最近的照片 id -> 同相簿的所有 id，供引用照片時使用
def is_member(user):
    if load_profile(user): return True
    c=db(); row=c.execute("SELECT 1 FROM meals WHERE user=? LIMIT 1",(user,)).fetchone(); c.close(); return bool(row)

# ---------- 相簿 ----------
ALBUM_WAIT=8; _albums=collections.OrderedDict(); _album_cond=threading.Condition()
def collect_album(ev):
    """相簿每張照片是獨立且無序的事件。第一個到的負責等齊並合併，其餘回傳 None。"""
    msg=ev.get("message") or {}; iset=msg.get("imageSet") or {}
    if msg.get("type")!="image" or iset.get("total",1)<=1 or not iset.get("id"): return ev
    key=(ev.get("source",{}).get("userId"),iset["id"]); total=iset["total"]
    with _album_cond:
        a=_albums.get(key)
        if a is None:
            a=_albums[key]={"ids":{iset.get("index",1):msg["id"]},"done":False}
            while len(_albums)>200: _albums.popitem(last=False)
            end=time.monotonic()+ALBUM_WAIT
            while len(a["ids"])<total and time.monotonic()<end: _album_cond.wait(end-time.monotonic())
            a["done"]=True
            return {**ev,"message":{**msg,"ids":[a["ids"][k] for k in sorted(a["ids"])]}}
        if not a["done"]:
            a["ids"][iset.get("index",len(a["ids"])+1)]=msg["id"]; _album_cond.notify_all(); return None
    return ev   # 太晚到的照片單獨處理，不會漏掉

_user_locks={}; _locks_guard=threading.Lock()
def process(ev, deadline):
    """背景執行；同一位使用者依序處理，任何錯誤都要讓使用者知道。"""
    ev=collect_album(ev)
    if ev is None: return
    user=ev.get("source",{}).get("userId","unknown")
    with _locks_guard: lock=_user_locks.setdefault(user,threading.Lock())
    with lock:
        _ctx.deadline=deadline
        try: handle(ev)
        except Exception as e:
            traceback.print_exc(); log_err("handle",e)
            try: reply(ev["replyToken"],"⚠️ 處理時發生問題。請先傳「今日」確認有沒有記錄到，沒有的話再傳一次。",[btn("今日進度","cmd:今日")])
            except Exception as e2: log_err("reply",e2)

def reply_flex(token, alt, contents, quick=None):
    msg={"type":"flex","altText":alt[:300],"contents":contents}
    if quick: msg["quickReply"]={"items":quick}
    line_post("message/reply",{"replyToken":token,"messages":[msg]})

def daily_targets(user):
    ib=load_profile(user)
    w=ib.get("weight") or 60; act=ib.get("activity","中")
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
    return kcal_t,p_t,max(carb_t,0),fat_t

def meal_card(meal_id, items, kcal, p, carb, fat, extra=None, today=None, day=None):
    fill=f"#{meal_id} 改成：{items}"
    pb=lambda label,data: {"type":"button","style":"secondary","height":"sm","action":{"type":"postback","label":label,"data":data,"displayText":label}}
    pct=lambda a,b: f"{a/b*100:.0f}%" if b else "-"
    def row(label, val, color):
        return {"type":"box","layout":"horizontal","contents":[
            {"type":"text","text":label,"size":"sm","color":"#555555","flex":2},
            {"type":"text","text":val,"size":"sm","align":"end","weight":"bold","color":color,"flex":3,"wrap":True}]}
    return {"type":"bubble","body":{"type":"box","layout":"vertical","spacing":"md","contents":[
        {"type":"text","text":f"餐飲名稱 (Meal) #{meal_id}"+(f"｜記錄在 {day}" if day and day!=str(date.today()) else ""),"size":"xs","color":"#888888"},
        {"type":"text","text":items[:300] or "餐點","weight":"bold","size":"lg" if len(items)<=40 else "sm","wrap":True},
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
           row("熱量",f"{today[0]:.0f}/{today[4]} ({pct(today[0],today[4])})","#111111"),
           row("還差熱量",f"{max(today[4]-today[0],0):.0f} kcal" if today[4]>today[0] else f"超出{today[0]-today[4]:.0f} kcal","#111111"),
           row("蛋白質",f"{today[1]:.0f}/{today[5]}g ({pct(today[1],today[5])})","#2563EB"),
           row("碳水",f"{today[2]:.0f}/{today[6]}g ({pct(today[2],today[6])})","#059669"),
           row("脂肪",f"{today[3]:.0f}/{today[7]}g ({pct(today[3],today[7])})","#DC2626")] if today else []),
        {"type":"separator"}]},
      "footer":{"type":"box","layout":"vertical","spacing":"sm","contents":[
        {"type":"box","layout":"horizontal","spacing":"sm","contents":[
          {"type":"button","style":"primary","color":"#22C55E","height":"sm","action":{"type":"postback","label":"修正","data":f"edit:{meal_id}","displayText":"修正這餐",
            "inputOption":"openKeyboard","fillInText":fill if len(fill)<=300 else f"#{meal_id} "}},
          pb("只吃一半",f"scale:{meal_id}:0.5")]},
        {"type":"box","layout":"horizontal","spacing":"sm","contents":[
          pb("再吃一次",f"again:{meal_id}"),
          {"type":"button","style":"secondary","height":"sm","action":{"type":"datetimepicker","label":"改日期","data":f"moveday:{meal_id}","mode":"date","initial":day or str(date.today()),"max":str(date.today())}}]},
        pb("移除這餐",f"delete:{meal_id}")]}}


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
    ib=load_profile(user); level=ib.get("level","初階"); goal=ib.get("goal","增肌")
    sets,rest,cardio=LEVELS[level]
    wd=date.today().weekday()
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
    lines.append("要修改就直接說，例如「#編號 飯改半碗」；刪除：傳「刪 #編號」")
    return "\n".join(lines)

def status():
    ai="gemini" if GEMINI_KEY else "openai" if OPENAI_KEY else "OFF"
    return f"LINE nutrition bot ok | AI: {ai} | storage: {'postgres' if DATABASE_URL else 'TEMPORARY sqlite (data lost on restart/redeploy)'}"

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body=self.rfile.read(int(self.headers.get("Content-Length",0)))
        sig=self.headers.get("x-line-signature","")
        expect=base64.b64encode(hmac.new(SECRET.encode(),body,hashlib.sha256).digest()).decode()
        if SECRET and not hmac.compare_digest(sig,expect):
            self.send_response(403); self.end_headers(); return
        try: events=json.loads(body or b"{}").get("events",[])
        except (ValueError,AttributeError): self.send_response(400); self.end_headers(); return
        # 先回 200 再背景處理，AI 再慢也不會卡住其他人
        deadline=time.monotonic()+45
        for ev in events: threading.Thread(target=process,args=(ev,deadline)).start()
        self.send_response(200); self.send_header("Content-Length","2"); self.end_headers(); self.wfile.write(b"ok")
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(status().encode())
    def log_message(self,*a): pass

if __name__=="__main__":
    port=int(os.environ.get("PORT",8080)); print(f"listening :{port}",status(),flush=True)
    if not SECRET: print("WARNING LINE_CHANNEL_SECRET not set: requests are NOT verified",flush=True)
    ThreadingHTTPServer(("0.0.0.0",port),H).serve_forever()
