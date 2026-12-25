"""離線測試：不連 LINE 與 AI。執行：python -m unittest
設定 TEST_DATABASE_URL（僅限 localhost，會清空資料表）可改在 Postgres 上跑同一套測試。"""
import datetime as D, http.client, io, json, os, tempfile, threading, time, unittest, urllib.error
for k in ("DATABASE_URL","LINE_CHANNEL_SECRET","OPENAI_API_KEY","GEMINI_API_KEY"): os.environ.pop(k,None)
import app as A
TEST_PG=os.environ.get("TEST_DATABASE_URL","")
if TEST_PG and "@localhost" not in TEST_PG and "@127.0.0.1" not in TEST_PG: raise SystemExit("TEST_DATABASE_URL 只能指向 localhost")

FULL="inbody 體重50 身高160 生日1997/12/3 骨骼肌19 體脂25 目標減脂 女生 訓練量中"
SHOT="燙地瓜葉100g 去皮瘦雞胸肉 105.9 克 紫米五穀飯 91.2 克 毛豆 40 克 無糖豆漿約 214.5 克 16.5克的蔥鹽醬 80 克去皮橘子"
def edit(i,items,k,p,c,f): return {"intent":"edit_meal","meal_id":i,"items":items,"delta":{"kcal":k,"protein":p,"carb":c,"fat":f}}
def meal(**k): return {**dict(intent="meal",kcal=400,protein=30,carb=40,starch=30,fat=12,fiber=5,confidence="中",items="雞胸、白飯、青菜、蛋"),**k}

class Base(unittest.TestCase):
    def setUp(s):
        s.tmp=tempfile.TemporaryDirectory(ignore_cleanup_errors=True); A.DB=os.path.join(s.tmp.name,"b.db"); A.GEMINI_KEY="x"
        if TEST_PG:
            A.DATABASE_URL=TEST_PG; c=A.db()
            for n in ("inbody","meals","exercise","weights","photos","trash","pending"): c.execute(f"DROP TABLE IF EXISTS {n}")
            c.commit(); c.close(); A._db_ready.clear()
        A._albums.clear(); A._group_photos.clear(); A.ALBUM_WAIT=.5
        s.images=[]; s.sent=[]; s.prompts=[]; s.ai=meal(); s.delay=0; s.flex_fail=False
        A.download_image=lambda mid:mid
        A.urllib.request.urlopen=s.net; s.real_today=A.date
    def tearDown(s): A.date=s.real_today; s.tmp.cleanup()
    def net(s,req,timeout=0):
        body=json.loads(req.data)
        if "googleapis" in req.full_url:
            s.prompts.append(body["contents"][0]["parts"][0]["text"]); s.images.append([p["inline_data"]["data"] for p in body["contents"][0]["parts"][1:]]); time.sleep(s.delay)
            if isinstance(s.ai,Exception): raise s.ai
            a=s.ai.pop(0) if isinstance(s.ai,list) else s.ai
            if isinstance(a,Exception): raise a
            t=a if isinstance(a,str) else json.dumps(a)
            return io.BytesIO(json.dumps({"candidates":[{"content":{"parts":[{"text":t}]}}]}).encode())
        if "reply" in req.full_url:
            m=body["messages"][0]
            if m["type"]=="flex" and s.flex_fail: raise OSError("flex")
            s.sent.append(m)
        return io.BytesIO(b"{}")
    def ev(s,**k): return {"replyToken":"r","source":{"type":"user","userId":"U"},**k}
    def run_ev(s,ev):
        s.sent.clear(); A.process(ev,time.monotonic()+45)
        self_msgs=[m.get("text") or json.dumps(m,ensure_ascii=False) for m in s.sent]
        return self_msgs[0] if len(self_msgs)==1 else self_msgs
    def say(s,t): return s.run_ev(s.ev(type="message",message={"type":"text","text":t}))
    def img(s,i,**k): return s.run_ev(s.ev(type="message",message={"type":"image","id":i,**k}))
    def tap(s,data,uid="U"): return s.run_ev({**s.ev(type="postback",postback={"data":data}),"source":{"type":"user","userId":uid}})
    def buttons(s): return [i["action"]["data"] for i in s.sent[0].get("quickReply",{}).get("items",[])]
    def q(s,sql):
        c=A.db(); r=c.execute(sql).fetchall(); c.close(); return r
    def n(s,t="meals"): return s.q(f"SELECT count(*) FROM {t}")[0][0]
    def as_today(s,*d):
        class F(s.real_today):
            @classmethod
            def today(c): return D.date(*d)
        A.date=F

class AlwaysReply(Base):
    def test_screenshot(s):
        for t in (SHOT,SHOT.replace(" ","\n")):
            s.assertIn("已記錄",s.say(t)); s.assertIn(t,s.prompts[-1])
        s.assertEqual(s.n(),2)
    def test_ai_down_then_retry(s):
        for e in (urllib.error.HTTPError("u",429,"q",{},io.BytesIO(b"")),TimeoutError(),):
            s.ai=e; s.assertIn("沒有記錄",s.say(SHOT)); s.assertIn("retry:x",s.buttons()); s.assertEqual(s.n(),0)
        s.ai=meal(); s.assertIn("已記錄",s.tap("retry:x")); s.assertIn(SHOT,s.prompts[-1]); s.assertEqual(s.n(),1)
        s.assertIn("已經處理過",s.tap("retry:x")); s.assertEqual(s.n(),1)
    def test_image_retry(s):
        s.ai=TimeoutError(); s.assertIn("沒有記錄",s.img("P")); s.ai=meal(type="meal"); s.assertIn("已記錄",s.tap("retry:x"))
    def test_bad_ai_output(s):
        for a in ("抱歉","[1]",{"intent":"meal","items":"x"}):
            s.ai=a; s.assertIn("沒有記錄",s.say("飯")); s.assertEqual(s.n(),0)
        s.ai=meal(kcal="約450 kcal",fiber=None,starch=None,items=["飯","蛋"]); s.assertIn("450",s.say("飯"))
    def test_flex_failure_falls_back(s):
        s.flex_fail=True; s.assertIn("已記錄",s.say("飯")); s.assertEqual(s.n(),1)
    def test_other_types(s):
        for t in ("sticker","audio","video","location"):
            s.assertIn("文字和照片",s.run_ev(s.ev(type="message",message={"type":t,"id":"1"})))
        e=s.ev(type="message",message={"type":"sticker","id":"1"}); e["source"]={"type":"group","userId":"U"}; s.assertEqual(s.run_ev(e),[])
    def test_unexpected_error(s):
        old=A.advice; A.advice=lambda u:1/0
        try: s.assertIn("發生問題",s.say("今日"))
        finally: A.advice=old
    def test_menu_and_labels_need_no_ai(s):
        s.ai=AssertionError()
        for t in ("今日","食譜","週報","個人設定","今日進度","食譜查詢","今日進度？"): s.assertNotIn("忙碌",s.say(t))
        s.assertEqual(s.prompts,[])
        s.ai="【課表】深蹲"
        for t in ("運動","建議食譜","運動建議"): s.assertIsInstance(s.say(t),str)
        s.assertEqual(s.n(),0)
    def test_webhook_not_blocked(s):
        s.delay=1.5; srv=A.ThreadingHTTPServer(("127.0.0.1",0),A.H); threading.Thread(target=srv.serve_forever,daemon=True).start()
        t0=time.time()
        for u in "abc":
            b=json.dumps({"events":[{**s.ev(type="message",message={"type":"text","text":"飯"}),"source":{"type":"user","userId":u}}]}).encode()
            c=http.client.HTTPConnection("127.0.0.1",srv.server_port); c.request("POST","/",b); r=c.getresponse(); s.assertEqual((r.status,r.read()),(200,b"ok"))
        s.assertLess(time.time()-t0,1)
        while len(s.sent)<3 and time.time()-t0<6: time.sleep(.05)
        s.assertEqual(len(s.sent),3); s.assertLess(time.time()-t0,4); s.assertEqual(s.n(),3); srv.shutdown(); srv.server_close()

class Profile(Base):
    def test_partial_update_keeps_rest(s):
        s.say(FULL); s.say("配比 蛋白30 碳水45 脂肪25"); s.assertIn("已更新",s.say("inbody 體脂24"))
        p=A.load_profile("U"); s.assertEqual((p["weight"],p["fat_pct"],p["macro"],p["goal"]),(50,24,[30,45,25],"減脂"))
        s.say("inbody"); s.assertEqual(A.load_profile("U"),p)
    def test_legacy_null_profile(s):
        c=A.db(); c.execute("INSERT INTO inbody VALUES('U',?)",(json.dumps({"weight":None,"height":None,"birth":None,"goal":"增肌","tdee":None}),)); c.commit(); c.close()
        s.assertIn("今日進度",s.say("今日")); s.assertIn("已記錄",s.say("雞胸"))
    def test_bad_values_not_saved(s):
        s.say(FULL); s.assertIn("不合理",s.say("inbody 體重500")); s.assertEqual(A.load_profile("U")["weight"],50)
        s.assertIn("不合理",s.say("inbody 生日1997/13/40"))
    def test_weight_updates_target(s):
        s.say(FULL); a=A.daily_targets("U"); s.say("體重是60公斤"); s.assertGreater(A.daily_targets("U"),a)
        s.say("刪體重")
        s.assertIn("不合理",s.say("體重 5000"))
    def test_card_and_today_agree(s):
        s.say(FULL); s.say("配比 蛋白30 碳水45 脂肪25"); s.assertIn(f"/ {A.daily_targets('U')[1]}g",s.say("今日"))
    def test_ai_profile_needs_confirm(s):
        s.say(FULL); s.ai={"intent":"profile","fields":{"fat_pct":"24%","goal":"增肌減脂"}}
        s.assertIn("25.0 → 24.0",s.say("體脂改成24 目標改增肌減脂")); s.assertEqual(A.load_profile("U")["fat_pct"],25)
        s.tap("setprofile:x"); p=A.load_profile("U"); s.assertEqual((p["fat_pct"],p["goal"],p["weight"]),(24,"增肌減脂",50))
    def test_tdee(s):
        s.say(FULL); s.say("TDEE 1800"); s.assertEqual(A.daily_targets("U")[0],1800); s.say("tdee 0"); s.assertNotIn("tdee",A.load_profile("U"))
        s.assertIn("800",s.say("TDEE 200"))
    def test_inbody_photo(s):
        s.say(FULL); s.ai={"type":"inbody","bmr":"1200","tdee":None,"weight":51.2,"muscle":None,"fat_pct":24}
        s.assertIn("InBody 已更新",s.img("I")); s.assertEqual(A.load_profile("U")["height"],160)

class Dates(Base):
    def day(s): return s.q("SELECT day FROM meals ORDER BY id DESC LIMIT 1")[0][0]
    def test_fraction_is_not_date(s):
        for t in ("1/2碗飯","1/2 碗飯","1/2個便當"):
            s.say(t); s.assertEqual(s.day(),str(A.date.today())); s.assertIn(t,s.prompts[-1])
    def test_new_year(s):
        s.as_today(2027,1,2); s.assertIn("記錄在 2026-12-31",s.say("12/31 雞胸150g")); s.assertEqual(s.day(),"2026-12-31")
        s.assertIn("2026-12-31",s.say("運動紀錄 12/31 羽球90分鐘")); s.assertIn("2026-12-31",s.say("12/31"))
        s.say("昨天吃了雞胸"); s.assertEqual(s.day(),"2027-01-01")
    def test_future_and_invalid(s):
        s.as_today(2026,12,25); s.assertIn("還沒到",s.say("12/28 雞胸")); s.assertIn("還沒到",s.say("2027-01-01 雞胸")); s.assertEqual(s.n(),0)
        s.assertIn("不是正確",s.say("13/45"))
    def test_ai_date(s):
        s.as_today(2026,12,25); s.ai=meal(date="2026-12-24"); s.say("我昨晚吃了雞胸"); s.assertEqual(s.day(),"2026-12-24")
        s.ai=meal(date="空"); s.say("飯"); s.assertEqual(s.day(),"2026-12-25")

class Natural(Base):
    def test_not_recorded_as_meal(s):
        for a,exp in (({"intent":"chat","reply":"不客氣"},"不客氣"),({"intent":"query","what":"today"},"今日進度"),({"intent":"query","what":"week"},"近7天"),
                      ({"intent":"query","what":"day","date":"2026-01-01"},"2026-01-01"),({"intent":"unclear"},"不太確定"),({"intent":"怪"},"不太確定")):
            s.ai=a; s.assertIn(exp,s.say("隨便說一句")); s.assertEqual(s.n(),0)
    def test_unclear_then_meal(s):
        s.ai={"intent":"unclear"}; s.say("阿嬤的愛"); s.ai=meal(); s.assertIn("已記錄",s.tap("asmeal:x")); s.assertIn("必須是 meal",s.prompts[-1])
    def test_exercise_and_weight(s):
        s.ai={"intent":"exercise","kind":"跑步","minutes":30}; s.assertIn("30 分鐘",s.say("跑步30分鐘")); s.assertEqual(s.n("exercise"),1)
        s.tap(s.buttons()[0]); s.assertEqual(s.n("exercise"),0)
        s.ai={"intent":"exercise","kind":"跑步","minutes":0}; s.assertIn("多久",s.say("我去跑步了")); s.assertEqual(s.n("exercise"),0)
        s.ai={"intent":"weight","weight":"50.5"}; s.assertIn("50.5kg",s.say("早上量50.5公斤"))
    def test_edit_and_undo(s):
        s.say("雞胸"); s.ai=edit(1,"雞胸、半碗飯",-100,-2,-22,0)
        s.assertIn("已修正 #1",s.say("剛剛那餐飯改成半碗")); s.assertIn("#1",s.prompts[-1]); s.assertEqual(s.q("SELECT kcal FROM meals"),[(300,)])
        s.say("復原"); s.assertEqual(s.q("SELECT kcal,note FROM meals"),[(400,"雞胸、白飯、青菜、蛋")])
        s.ai=edit(99,"x",0,0,0,0); s.assertIn("找不到",s.say("改一下")); s.assertEqual(s.n(),1)
    def test_delete_confirms(s):
        s.say("雞胸"); s.ai={"intent":"delete_meal","meal_ids":[1]}; s.assertIn("要刪除",s.say("剛剛那餐刪掉")); s.assertEqual(s.n(),1)
        s.tap(s.buttons()[0]); s.assertEqual(s.n(),0); s.tap("cmd:復原"); s.assertEqual(s.n(),1)

class Nutrition(Base):
    def vals(s): return s.q("SELECT kcal,p,c,f FROM meals WHERE id=1")[0]
    def test_edit_only_adds_difference(s):
        """實際案例：地瓜葉 +60g 後碳水不可從 66g 變 43g。"""
        s.ai=meal(kcal=490,protein=42,carb=66,fat=7,items="燙地瓜葉100g、雞胸105.9g"); s.say(SHOT)
        for t in ("剛剛那餐燙地瓜葉增加60g","#1 地瓜葉增加60g"):
            s.ai=edit(1,"燙地瓜葉160g、雞胸105.9g",18,2,2.5,.2); s.assertIn("160g",s.say(t))
        s.assertIn("碳水66g",s.prompts[1]); s.assertEqual([round(x,1) for x in s.vals()],[526,46,71,7.4]); s.assertEqual(len(s.prompts),3)
        s.say("復原"); s.say("復原"); s.assertEqual(s.vals(),(490,42,66,7))
    def test_edit_never_negative_and_needs_delta(s):
        s.say("飯"); s.ai=edit(1,"水",-999,-99,-99,-99); s.say("都刪掉"); s.assertEqual(s.vals(),(0,0,0,0))
        s.ai=meal(intent="edit_meal",meal_id=1); s.assertIn("沒有記錄",s.say("改一下")); s.assertEqual(s.vals(),(0,0,0,0))
    def test_mismatch_is_rechecked(s):
        bad=meal(kcal=523,protein=45,carb=43,fat=6); good=meal(kcal=510,protein=43,carb=68,fat=7)
        s.ai=[bad,good]; s.say("飯"); s.assertEqual(s.vals()[0],510); s.assertIn("重新逐項核對",s.prompts[1]); s.assertEqual(s.n(),1)
        for second in (bad,TimeoutError(),"壞掉",{"intent":"chat","reply":"x"}):
            s.ai=[dict(bad),second]+[TimeoutError()]*2; s.assertIn("低",s.say("飯"))
        s.assertEqual(s.n(),5)
    def test_photo_rechecked(s):
        s.ai=[meal(type="meal",kcal=900),meal(type="meal")]; s.img("P"); s.assertEqual(s.vals()[0],400); s.assertEqual(s.images,[["P"],["P"]])
    def test_normal_values_not_rechecked(s):
        for m in (dict(kcal=280,protein=16,carb=10,fat=19),dict(kcal=490,protein=42,carb=66,fat=7),dict(kcal=5,protein=0,carb=1,fat=0)):
            s.prompts.clear(); s.ai=meal(**m); s.say("飯"); s.assertEqual(len(s.prompts),1)

class Commands(Base):
    def test_edit_spacing(s):
        s.say("雞胸"); s.ai=edit(1,"雞胸200g",50,10,0,1)
        for t in ("改 #1雞胸200g","#1 飯改半碗","改 #1 雞胸200g\n白飯半碗"): s.assertIn("已修正",s.say(t)); s.assertIn(t,s.prompts[-1])
        s.assertEqual(s.n(),1); s.say("加 2 顆蛋"); s.assertIn("使用者訊息：\n加 2 顆蛋",s.prompts[-1])
    def test_delete_restore(s):
        for _ in range(3): s.say("飯")
        s.assertIn("找不到",s.say("刪 #99")); s.assertIn("2 餐",s.say("刪 #1、#2")); s.say("復原"); s.assertEqual(s.n(),3)
        s.tap("deleteall:today"); s.assertEqual(s.n(),0); s.say("復原"); s.assertEqual(s.n(),3)
    def test_delete_food_text_is_not_id(s):
        s.ai={"intent":"unclear"}; s.say("刪除 雞胸150g"); s.assertIn("不太確定",s.sent[0]["text"])
    def test_other_users_buttons(s):
        s.say("飯"); s.assertIn("不是你的",s.tap("delete:1","X")); s.assertIn("不是你的",s.tap("edit:1","X")); s.assertEqual(s.n(),1)
    def test_exercise_durations(s):
        for t,m,k in (("羽球1.5小時",90,"羽球"),("跑步30分",30,"跑步"),("重訓1小時20分鐘",80,"重訓"),("瑜珈半小時",30,"瑜珈"),("12/22 羽球90分鐘",90,"羽球"),("游泳1個半小時",90,"游泳"),("爬山2小時半",150,"爬山")):
            s.say("運動紀錄 "+t); s.assertEqual(s.q("SELECT minutes,kind FROM exercise ORDER BY id DESC LIMIT 1"),[(m,k)],t)
    def test_similar_second_meal(s):
        s.ai=meal(type="meal"); s.img("a"); s.assertIn("新的一餐",s.img("b")); s.assertEqual(s.n(),1); s.tap("newmeal:x"); s.assertEqual(s.n(),2)
    def test_image_other_and_exercise(s):
        s.ai={"type":"other"}; s.assertIn("看不出食物",s.img("c")); s.ai={"type":"exercise","kind":"跑","minutes":30,"kcal":None}; s.assertIn("30 分鐘",s.img("d"))
    def test_mention(s):
        s.assertEqual(A.strip_mentions({"text":"😀@凱蒂斯 飲控營養 今日","mention":{"mentionees":[{"index":2,"length":9,"isSelf":True}]}}),"😀 今日")
    def test_every_postback_from_menu(s):
        s.say("選單")
        for b in s.buttons(): s.ai="內容"; s.assertNotIn("發生問題",str(s.tap(b)))

class Card(Base):
    def test_buttons_shape(s):
        s.ai=meal(items="地瓜葉100g、雞胸105.9g"); s.say(SHOT); card=s.sent[0]["contents"]; acts=[]
        def walk(x):
            if isinstance(x,dict):
                if "action" in x: acts.append(x["action"])
                for v in x.values(): walk(v)
            elif isinstance(x,list):
                for v in x: walk(v)
        walk(card); by={a["label"]:a for a in acts}
        s.assertEqual(set(by),{"修正","只吃一半","再吃一次","改日期","移除這餐"}); s.assertEqual(by["修正"]["fillInText"],"#1 改成：地瓜葉100g、雞胸105.9g")
        s.assertTrue(all(len(a["label"])<=20 and len(a["data"])<=300 for a in acts))
        long=A.meal_card(1,"雞"*400,1,1,1,1)["footer"]["contents"][0]["contents"][0]["action"]; s.assertLessEqual(len(long["fillInText"]),300)
    def test_half_again_undo(s):
        s.say("飯"); s.tap("scale:1:0.5"); s.assertEqual(s.q("SELECT kcal FROM meals"),[(200,)]); s.assertEqual(s.buttons(),["cmd:復原"]); s.tap("cmd:復原")
        s.assertEqual(s.q("SELECT kcal FROM meals"),[(400,)]); s.tap("again:1"); s.assertEqual(s.n(),2); s.assertIn("不是你的",s.tap("again:1","X"))
    def test_move_day(s):
        s.as_today(2026,12,25); s.say("飯"); mv=lambda d: s.run_ev(s.ev(type="postback",postback={"data":"moveday:1","params":{"date":d}}))
        s.assertIn("2026-12-24",mv("2026-12-24")); s.assertEqual(s.q("SELECT day FROM meals"),[("2026-12-24",)]); s.assertIn("還沒到",mv("2026-12-30"))
        s.say("復原"); s.assertEqual(s.q("SELECT day FROM meals"),[("2026-12-25",)])
    def test_fill_in_replaces_whole_meal(s):
        s.say("飯"); s.assertIn("已修正",s.say("#1 改成：雞胸100g")); s.assertIn("只計算這裡列出",s.prompts[-1]); s.assertNotIn("原餐點",s.prompts[-1])
    def test_undo_keeps_id(s):
        s.say("飯"); s.tap("delete:1"); s.say("復原"); s.assertEqual(s.q("SELECT id FROM meals"),[(1,)]); s.say("飯"); s.assertEqual(s.n(),2)
    def test_legacy_trash(s):
        c=A.db(); c.execute("INSERT INTO trash(user,data) VALUES(?,?)",("U",json.dumps(["2026-12-24",1,2,3,4,"舊餐"]))); c.commit(); c.close(); s.assertIn("舊餐",s.say("復原"))
    def test_recent(s):
        s.assertIn("還沒有",s.say("最近吃過"))
        for x in "甲甲乙": s.ai=meal(items=x); s.say("吃")
        s.assertEqual(s.say("再吃一次").count("kcal"),2); s.tap(s.buttons()[1]); s.assertEqual(s.q("SELECT note FROM meals ORDER BY id DESC LIMIT 1"),[("甲",)])

class Photos(Base):
    def album(s,idx,total,src=None):
        ths=[]
        for i in idx:
            e=s.ev(type="message",message={"type":"image","id":f"p{i}","imageSet":{"id":"S","index":i,"total":total}})
            if src: e["source"]=src
            th=threading.Thread(target=A.process,args=(e,time.monotonic()+45)); th.start(); ths.append(th); time.sleep(.02)
        for th in ths: th.join()
    def test_album_merged_any_order(s):
        s.album([3,1,2],3); s.assertEqual(s.images,[["p1","p2","p3"]]); s.assertEqual((s.n(),len(s.sent)),(1,1)); s.assertIn("共有 3 張",s.prompts[0])
    def test_album_missing_then_late(s):
        s.album([1,2],3); s.assertEqual(s.images,[["p1","p2"]]); s.ai=meal(items="湯"); s.album([3],3); s.assertEqual(s.images[-1],["p3"]); s.assertEqual(s.n(),2)
    def test_album_retry_keeps_all(s):
        s.ai=TimeoutError(); s.album([1,2],2); s.ai=meal(); s.images.clear(); s.tap("retry:x"); s.assertEqual(s.images,[["p1","p2"]])
    def test_too_many(s):
        s.assertIn("最多",s.img("x",ids=[str(i) for i in range(11)])); s.assertEqual(s.prompts,[])
    def test_same_photo(s):
        s.img("P"); s.assertIn("已經記成 #1",s.img("P")); s.tap("forceimg:x"); s.assertEqual(s.n(),2)
        s.tap("delete:1"); s.tap("delete:2"); s.assertIn("已記錄",s.img("P"))
    def test_similar_confirmed_photo_is_remembered(s):
        s.img("a"); s.img("b"); s.tap("newmeal:x"); s.assertIn("已經記成 #2",s.img("b"))
    def test_download_failure(s):
        def boom(m): raise OSError()
        A.download_image=boom; s.assertIn("下載失敗",s.img("P")); A.download_image=lambda m:m; s.assertIn("已記錄",s.tap("retry:x"))

class Group(Base):
    def g(s,m,uid="U"): return s.run_ev({**s.ev(type="message",message=m),"source":{"type":"group","groupId":"G","userId":uid}})
    def at(s,t,**k): return {"type":"text","text":"@bot "+t,"mention":{"mentionees":[{"index":0,"length":4,"isSelf":True}]},**k}
    def test_photo_rules(s):
        s.assertEqual(s.g({"type":"image","id":"P"}),[]); s.assertEqual((s.n(),s.prompts),(0,[]))
        s.assertIn("已記錄",s.g(s.at("記這張",quotedMessageId="P"))); s.assertEqual(s.images,[["P"]])
        s.ai=meal(items="湯"); s.assertIn("已記錄",s.g({"type":"image","id":"Q"})); s.ai={"type":"other"}; s.assertEqual(s.g({"type":"image","id":"R"}),[])
    def test_quoted_after_restart(s): s.assertIn("已記錄",s.g(s.at("",quotedMessageId="Z")))
    def test_quoted_text_is_not_photo(s): s.g(s.at("今日",quotedMessageId="Z")); s.assertEqual(s.images,[])
    def test_text_needs_mention_except_fill_in(s):
        s.assertEqual(s.g({"type":"text","text":"飯"}),[]); s.g(s.at("飯")); s.assertIn("已修正",s.g({"type":"text","text":"#1 改成：雞胸"}))
        s.assertEqual(s.g({"type":"text","text":"#1 改成：雞胸"},"X"),[]); s.assertEqual(s.g({"type":"text","text":"#1 好笑"}),[])
    def test_join_and_no_user(s):
        s.assertIn("大家好",s.run_ev({"type":"join","replyToken":"r","source":{"type":"group","groupId":"G"}}))
        e=s.ev(type="message",message=s.at("飯")); e["source"]={"type":"group"}; s.assertIn("身分",s.run_ev(e)); s.assertEqual(s.n(),0)

class FoodTable(Base):
    def test_units(s):
        g=lambda t:A.estimate_text(t)
        s.assertEqual(g("豆漿300ml")[4],["豆漿300g"]); s.assertEqual(g("雞胸150公克")[4],["雞胸150g"]); s.assertEqual(g("2顆雞蛋")[4],["雞蛋110g"])
        s.assertEqual(g("希臘優格1杯")[4],["希臘優格×1"]); s.assertIsNone(g("燙地瓜葉100g")); s.assertEqual(g("去皮瘦雞胸肉 105.9 克")[4],["雞胸105.9g"])
        s.assertEqual(g("雞胸 2顆雞蛋")[4],["雞胸100g","雞蛋110g"]); s.assertEqual(g("無糖豆漿約 214.5 克")[4],["豆漿214.5g"])
    def test_without_key(s):
        A.GEMINI_KEY=""; s.assertIn("已記錄",s.say("雞胸1份 白飯1碗")); s.assertIn("認不出",s.say("外星食物")); s.assertIn("沒設定",s.img("x"))

class Postgres(unittest.TestCase):
    def test_sql_translation(s):
        """沒有真的 Postgres：只確認轉換後不殘留 SQLite 語法、user 都有加引號。"""
        import re
        got=[]
        with open(A.__file__,encoding="utf-8") as f: src=f.read()
        class Cur:
            def execute(c,q,p): got.append(q)
            def fetchone(c): return (1,)
        pg=A.PG.__new__(A.PG); pg.cur=Cur(); pg.lastrowid=None
        for q in list(A.TABLES)+re.findall(r'execute\(\s*"((?:SELECT|INSERT|UPDATE|DELETE)[^"]+)"',src): pg.execute(q)
        s.assertGreater(len(got),30)
        for q in got:
            s.assertNotRegex(q,r'\?|AUTOINCREMENT|OR REPLACE|rowid|(?<!")\buser\b(?!")',q)

if __name__=="__main__": unittest.main()
