from http.server import HTTPServer, SimpleHTTPRequestHandler
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs
from pathlib import Path
import sqlite3, json, os, hashlib, secrets, datetime, ssl, socket, re, unicodedata, math
from collections import Counter

BASE = Path(__file__).resolve().parent
DB = BASE / 'user.db'
SESSIONS = {}
try:
    from openai import OpenAI
    _key = os.getenv('OPENAI_API_KEY')
    ai_client = OpenAI(api_key=_key) if _key else None
except Exception:
    ai_client = None

def now(): return datetime.datetime.now().isoformat(timespec='seconds')
def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    return con

def init_db():
    con=db(); con.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, student_id TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS profiles(user_id INTEGER PRIMARY KEY, ai_name TEXT DEFAULT 'AI', personality TEXT DEFAULT 'ハキハキしている情熱ムードメーカー', avatar TEXT DEFAULT '🤖', FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, class_date TEXT NOT NULL, content TEXT NOT NULL, keywords TEXT, important TEXT, sources TEXT, is_correct INTEGER NOT NULL, is_checked INTEGER NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS evaluations(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, rating TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL, FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS relearnings(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER, correction TEXT NOT NULL, source TEXT, created_at TEXT NOT NULL, FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE SET NULL);
    CREATE TABLE IF NOT EXISTS quizzes(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, lesson_id INTEGER NOT NULL, score INTEGER DEFAULT 0, total INTEGER DEFAULT 0, created_at TEXT NOT NULL, FOREIGN KEY(lesson_id) REFERENCES lessons(id) ON DELETE CASCADE);
    ''')
    
    columns = {row['name'] for row in con.execute('PRAGMA table_info(lessons)')}
    if 'unit' not in columns:
        con.execute("ALTER TABLE lessons ADD COLUMN unit TEXT DEFAULT ''")
    quiz_columns = {row['name'] for row in con.execute('PRAGMA table_info(quizzes)')}
    if 'questions' not in quiz_columns:
        con.execute("ALTER TABLE quizzes ADD COLUMN questions TEXT DEFAULT '[]'")
    if 'earned_points' not in quiz_columns:
        con.execute('ALTER TABLE quizzes ADD COLUMN earned_points INTEGER NOT NULL DEFAULT 10')
    if 'submission_id' not in quiz_columns:
        con.execute('ALTER TABLE quizzes ADD COLUMN submission_id TEXT')
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_quiz_submission ON quizzes(user_id, submission_id)')
    relearn_columns = {row['name'] for row in con.execute('PRAGMA table_info(relearnings)')}
    if 'earned_points' not in relearn_columns:
        con.execute('ALTER TABLE relearnings ADD COLUMN earned_points INTEGER NOT NULL DEFAULT 8')
    chat_columns = {row['name'] for row in con.execute('PRAGMA table_info(chats)')}
    if 'session_id' not in chat_columns:
        con.execute('ALTER TABLE chats ADD COLUMN session_id TEXT')
    con.execute('CREATE INDEX IF NOT EXISTS idx_chats_user_session ON chats(user_id, session_id, id)')
    con.commit(); con.close()

def pw_hash(p, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', p.encode(), salt.encode(), 120000).hex()
    return salt+'$'+h

def pw_ok(p, stored):
    try:
        salt,h=stored.split('$',1); return secrets.compare_digest(pw_hash(p,salt).split('$')[1],h)
    except: return False

def clean_chat_answer(text):
    # 装飾用の太字記号だけを除去し、数式やコードの演算子は残す。
    return re.sub(r'\*\*([^*\n]+)\*\*', r'\1', text or '')

# 全履歴をローカル検索する。日本語の分かち書きライブラリは不要。
CHAT_LESSON_LIMIT = 5
CHAT_CORRECTION_LIMIT = 5
CHAT_CONTEXT_CHARS = 12000

def search_normalize(value):
    return unicodedata.normalize('NFKC', str(value or '')).lower()

def search_terms(value):
    text = search_normalize(value)
    text = re.sub(r'について|教えてください|教えて|説明してください|説明して|とは|ですか|でしょうか|ください|何ですか|何か|わかりやすく', ' ', text)
    terms = set()
    for word in re.findall(r'[a-z0-9]+|[一-龯々ぁ-んァ-ヶー]+', text):
        if word.isascii():
            if len(word) >= 2: terms.add(word)
        else:
            for n in (2, 3):
                terms.update(word[i:i+n] for i in range(len(word)-n+1) if not all('ぁ' <= c <= 'ん' for c in word[i:i+n]))
    return terms

def retrieve_chat_knowledge(question, lessons, corrections):
    query = search_terms(question)
    docs = []
    for kind, rows, fields, focus in (
        ('lesson', lessons, ('unit','content','keywords','important'), ('unit','keywords')),
        ('correction', corrections, ('question','correction'), ('question',)),
    ):
        for row in rows:
            terms = search_terms(' '.join(str(row[k] or '') for k in fields))
            emphasized = search_terms(' '.join(str(row[k] or '') for k in focus))
            docs.append((kind, row, terms, emphasized))
    freq = Counter(t for _, _, terms, _ in docs for t in terms & query)
    ranked = {'lesson': [], 'correction': []}
    for kind, row, terms, emphasized in docs:
        matched = query & terms
        score = sum((1 + math.log((len(docs)+1)/(freq[t]+1))) * (2 if len(t)>=3 else 1) * (1.5 if t in emphasized else 1) for t in matched)
        if score > 0:
            ranked[kind].append((score, row['id'], row))
    selected = {}
    # 訂正を先に確保し、全体の文字数にも上限を設ける。
    remaining = CHAT_CONTEXT_CHARS
    for kind, limit, fields in (
        ('correction', CHAT_CORRECTION_LIMIT, ('question','correction','source')),
        ('lesson', CHAT_LESSON_LIMIT, ('class_date','unit','content','keywords','important','sources')),
    ):
        selected[kind] = []
        for _, _, row in sorted(ranked[kind], key=lambda x:(x[0],x[1]), reverse=True)[:limit]:
            item = dict(row)
            # 長い記録は質問に近い箇所を優先して抜粋する。
            for field in fields:
                value = str(item[field] or '')
                cap = 1600 if field in ('content','correction','important') else 400
                if len(value)>cap:
                    normalized = search_normalize(value)
                    positions = [normalized.find(t) for t in sorted(query,key=lambda t:(-len(t),t)) if t in normalized]
                    start = max(0, min(positions)-cap//4) if positions else 0
                    value = ('…' if start else '') + value[start:start+cap] + '…'
                item[field] = value
            size = sum(len(item[k]) for k in fields)+100
            if size <= remaining:
                selected[kind].append(item); remaining -= size
        # 最新の訂正を先に提示する。
        if kind == 'correction': selected[kind].sort(key=lambda x:x['id'], reverse=True)
    return selected['lesson'], selected['correction']

def ai_reply(uid, q):
    con=db()
    all_lessons=con.execute('SELECT id,class_date,unit,content,keywords,important,sources FROM lessons WHERE user_id=? ORDER BY id DESC',(uid,)).fetchall()
    all_corrections=con.execute('SELECT r.id,r.correction,r.source,c.question FROM relearnings r LEFT JOIN chats c ON c.id=r.chat_id AND c.user_id=r.user_id WHERE r.user_id=? ORDER BY r.id DESC',(uid,)).fetchall()
    prof=con.execute('SELECT * FROM profiles WHERE user_id=?',(uid,)).fetchone(); con.close()
    lessons, corrections = retrieve_chat_knowledge(q, all_lessons, all_corrections)
    knowledge='\n'.join([f"[{x['class_date']}] 単元:{x['unit']} / 内容:{x['content']} / キーワード:{x['keywords']} / 重要:{x['important']} / 情報源:{x['sources']}" for x in lessons])
    knowledge += '\n再学習で訂正された知識（同じ内容について以前の学習記録と矛盾する場合はこちらを優先）:\n' + '\n'.join([f"質問:{x['question'] or '未設定'} / 正しい情報:{x['correction']} (出典:{x['source']})" for x in corrections])
    if ai_client:
        system=f'''あなたは高校「情報Ⅰ」を学ぶ生徒が育てているAI「{prof['ai_name']}」で、生徒から教わった知識以外何も知りません。口調と性格は「{prof['personality']}」です。語尾や言葉選びに口調と性格を反映してください。
        \n高校生の学習仲間として会話し、Markdownの太字は使わないでください。
        \n重要: 以下の「生徒から教わった知識」だけを根拠に答えてください。再学習による訂正を古い学習内容より優先し、訂正同士が矛盾する場合は新しい訂正を優先してください。知識にないことは「まだ教わっていないのでわかりません」と明示してください。情報源があれば最後に示してください。
        \n\n生徒から教わった知識:\n{knowledge}'''
        try:
            r=ai_client.chat.completions.create(model=os.getenv('OPENAI_MODEL','gpt-4o-mini'),messages=[{'role':'system','content':system},{'role':'user','content':q}],temperature=0.3)
            return r.choices[0].message.content
        except Exception as e:
            return 'APIへの接続に失敗しました。 ('+str(e)[:80]+')'
    # API未設定でも基本的な挨拶・プロフィール質問には応じる。
    casual = re.sub(r'[\s、。！？?!]+', '', search_normalize(q))
    name, personality = prof['ai_name'], prof['personality']
    if casual in ('こんにちは', 'こんばんは', 'おはよう', 'おはようございます', 'やあ', 'はじめまして'):
        return f"{casual}！{name}です。今日も一緒に学ぼうね。"
    if re.fullmatch(r'(あなた|君|きみ|ai)?の?(名前|性格)(は|を教えて|は何|は何ですか|はどんな感じ|って何)?', casual):
        return f"名前は{name}、性格は{personality}だよ。"
    if not lessons and not corrections:
        return 'まだその内容は教わっていないよ。AI学習入力から教えてね。'
    # APIキーがない場合も再学習した正しい情報を優先して回答する。
    # 同じ質問、または元の質問と共通する特徴的な文字列がある場合に適用。
    import re
    def normalize(t):
        return re.sub(r'[\s\W_]+', '', str(t or ''), flags=re.UNICODE).lower()
    nq = normalize(q)
    for item in corrections:  # 新しい訂正を優先
        original = normalize(item['question'])
        if not original:
            continue
        if nq == original or (len(nq) >= 5 and nq in original) or (len(original) >= 5 and original in nq):
            return f"{item['correction']}\n情報源: {item['source'] or '未登録'}"
    # 訂正元の質問から抽出した語句が新しい質問と一致する場合も訂正を優先。
    stop = ('とは', 'について', '教えて', 'ください', 'ですか', '何ですか', '説明して', '意味', 'なに', '何')
    def topics(t):
        parts = re.split(r'[、。？！?！\s「」『』（）()・,:：]+', str(t or ''))
        out = []
        for part in parts:
            for word in stop:
                part = part.replace(word, ' ')
            out.extend(x for x in part.split() if len(x) >= 3)
        return out
    for item in corrections:
        if any(normalize(term) in nq for term in topics(item['question'])):
            return f"{item['correction']}\n情報源: {item['source'] or '未登録'}"
    # API未設定時も検索済みの関連記録を利用する。
    if lessons:
        x=lessons[0]; return f"教えてもらった内容では、{x['content']}\n重要事項: {x['important'] or '未登録'}\n情報源: {x['sources'] or '未登録'}"
    return 'その質問については、まだ十分に教わっていないのでわかりません。学習内容を「AI学習入力」から登録してください。'

def quiz_for(uid, lesson_id, mode='mixed'):
    import random, re
    con=db(); l=con.execute('SELECT * FROM lessons WHERE id=? AND user_id=?',(lesson_id,uid)).fetchone(); con.close()
    if not l: return []
    kws=[x.strip(' ・,、') for x in (l['keywords'] or '').replace('\n','、').split('、') if x.strip()]
    kws=list(dict.fromkeys(kws))
    source=l['sources'] or ''
    written=[{'q':f'「{k}」について、説明してください。','type':'text','answer':k,'source':source} for k in kws[:4]]
    written.extend([{'q':'それについて重要な事項を説明してください。','type':'text','answer':l['important'] or l['content'],'source':source}, {'q':'それに関連するキーワードを挙げてください。','type':'text','answer':l['content'],'source':source}])
    choices=[]
    # 登録済み文章中のキーワードを空欄にした問題。誤答候補は別の登録キーワード。
    corpus=(l['important'] or '')+'。'+(l['content'] or '')
    for k in kws:
        if len(kws)<4 or k not in corpus: continue
        sentence=next((x.strip() for x in re.split('[。\n]',corpus) if k in x),None)
        if not sentence: continue
        others=[v for v in kws if v!=k and v not in sentence]
        if len(others)<3: continue
        opts=[k]+others[:3];random.shuffle(opts)
        choices.append({'q':'次の空欄に入るキーワードを選んでください。「'+sentence.replace(k,'（　　）',1)+'」','type':'choice','options':opts,'correct_index':opts.index(k),'answer':k,'source':source})
        if len(choices)>=5:break
    if mode=='choice': return choices
    if mode=='text': return written[:10]
    return (choices[:3]+written[:3]) if choices else written[:6]

class Handler(SimpleHTTPRequestHandler):
    def _json(self,obj,status=200):
        b=json.dumps(obj,ensure_ascii=False).encode(); self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def _body(self):
        n=int(self.headers.get('Content-Length','0')); raw=self.rfile.read(n) if n else b'{}'; return json.loads(raw.decode() or '{}')
    def _uid(self):
        c=SimpleCookie(self.headers.get('Cookie')); sid=c.get('sid'); return SESSIONS.get(sid.value) if sid else None
    def _auth(self):
        u=self._uid()
        if not u: self._json({'error':'login required'},401); return None
        return u
    def do_GET(self):
        p=urlparse(self.path)
        if p.path=='/': self.path='/index.html'; return super().do_GET()
        if p.path=='/api/avatars':
            folder = BASE / 'avatars'
            extensions = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
            # キャラクター単位で選択し、各フォルダーのlevel1～3を成長画像として利用する。
            files = [f'character{i}' for i in range(1, 5)
                     if (folder / f'character{i}').is_dir()
                     and all((folder / f'character{i}' / f'level{stage}.png').is_file()
                             for stage in range(1, 4))]
            return self._json(files)
        if p.path=='/api/me':
            uid=self._auth()
            if not uid:return
            con=db(); u=con.execute('SELECT student_id FROM users WHERE id=?',(uid,)).fetchone(); prof=con.execute('SELECT * FROM profiles WHERE user_id=?',(uid,)).fetchone();
            stats={'lessons':con.execute('SELECT COUNT(*) FROM lessons WHERE user_id=?',(uid,)).fetchone()[0],'correct':con.execute("SELECT COUNT(*) FROM evaluations WHERE user_id=? AND rating='正しい'",(uid,)).fetchone()[0],'relearn':con.execute('SELECT COUNT(*) FROM relearnings WHERE user_id=?',(uid,)).fetchone()[0],'sources':con.execute("SELECT COUNT(*) FROM lessons WHERE user_id=? AND trim(coalesce(sources,''))<>''",(uid,)).fetchone()[0],'quizzes':con.execute('SELECT COUNT(*) FROM quizzes WHERE user_id=?',(uid,)).fetchone()[0]};
            quiz_points=con.execute('SELECT COALESCE(SUM(earned_points),0) FROM quizzes WHERE user_id=?',(uid,)).fetchone()[0]
            relearn_points=con.execute('SELECT COALESCE(SUM(earned_points),0) FROM relearnings WHERE user_id=?',(uid,)).fetchone()[0]
            con.close()
            points=stats['lessons']*10+relearn_points+quiz_points; level=min(10,max(1,points//100+1))
            return self._json({'student_id':u['student_id'],'profile':dict(prof),'stats':stats,'points':points,'level':level})
        if p.path=='/api/history':
            uid=self._auth()
            if not uid:return
            all_records = parse_qs(p.query).get('all', ['0'])[0] == '1'
            limit = '' if all_records else ' LIMIT 30'
            con=db(); out=[]
            for table,kind in [('lessons','学習'),('relearnings','再学習'),('quizzes','確認テスト')]:
                rows=con.execute(f'SELECT * FROM {table} WHERE user_id=? ORDER BY id DESC{limit}',(uid,)).fetchall()
                for r in rows:
                    record = dict(r)
                    if table == 'quizzes':
                        try:
                            record['questions'] = json.loads(record.get('questions') or '[]')
                        except (ValueError, TypeError):
                            record['questions'] = []
                        lesson = con.execute('SELECT unit FROM lessons WHERE id=? AND user_id=?', (r['lesson_id'], uid)).fetchone()
                        record['unit'] = lesson['unit'] if lesson else ''
                    out.append({'kind':kind,'created_at':r['created_at'],'data':record})
            groups = {}
            rows = con.execute("""SELECT c.*, (SELECT e.rating FROM evaluations e
                WHERE e.chat_id=c.id AND e.user_id=c.user_id ORDER BY e.id DESC LIMIT 1) AS rating
                FROM chats c WHERE c.user_id=? ORDER BY c.id""", (uid,))
            for row in rows:
                record = dict(row)
                key = ('session', row['session_id']) if row['session_id'] else ('legacy', row['id'])
                groups.setdefault(key, []).append(record)
            for turns in groups.values():
                first = turns[0]
                out.append({'kind':'チャット', 'created_at':first['created_at'],
                            'data':{**first, 'turns':turns, 'turn_count':len(turns)}})
            con.close(); out.sort(key=lambda x:x['created_at'],reverse=True); return self._json(out if all_records else out[:10])
        if p.path=='/api/lessons':
            uid=self._auth()
            if not uid:return
            con=db(); rows=[dict(x) for x in con.execute('SELECT * FROM lessons WHERE user_id=? ORDER BY class_date DESC,id DESC',(uid,))]; con.close(); return self._json(rows)
        if p.path=='/api/quiz':
            uid=self._auth()
            if not uid:return
            lid=int(parse_qs(p.query).get('lesson_id',['0'])[0]); mode=parse_qs(p.query).get('mode',['mixed'])[0]; return self._json(quiz_for(uid,lid,mode))
        return super().do_GET()
    def do_POST(self):
        p=urlparse(self.path); data=self._body()
        if p.path=='/api/register':
            sid=str(data.get('student_id','')).strip(); pw=str(data.get('password',''))
            if len(sid)<2 or len(pw)<4:return self._json({'error':'生徒IDは2文字以上、パスワードは4文字以上にしてください。'},400)
            try:
                con=db(); cur=con.execute('INSERT INTO users(student_id,password_hash,created_at) VALUES(?,?,?)',(sid,pw_hash(pw),now())); uid=cur.lastrowid; con.execute('INSERT INTO profiles(user_id) VALUES(?)',(uid,)); con.commit(); con.close(); return self._json({'ok':True})
            except sqlite3.IntegrityError:return self._json({'error':'その生徒IDは使用済みです。'},409)
        if p.path=='/api/login':
            con=db(); u=con.execute('SELECT * FROM users WHERE student_id=?',(str(data.get('student_id','')).strip(),)).fetchone(); con.close()
            if not u or not pw_ok(str(data.get('password','')),u['password_hash']):return self._json({'error':'生徒IDまたはパスワードが違います。'},401)
            sid=secrets.token_urlsafe(24); SESSIONS[sid]=u['id']; b=json.dumps({'ok':True}).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Set-Cookie',f'sid={sid}; HttpOnly; SameSite=Lax; Path=/'); self.send_header('Content-Length',str(len(b))); self.end_headers(); return self.wfile.write(b)
        if p.path=='/api/logout':
            c=SimpleCookie(self.headers.get('Cookie')); s=c.get('sid');
            if s: SESSIONS.pop(s.value,None)
            return self._json({'ok':True})
        uid=self._auth()
        if not uid:return
        if p.path=='/api/lesson':
            req=['class_date','content','is_correct','is_checked'];
            if not all(str(data.get(k,'')) for k in req): return self._json({'error':'必須項目を入力してください。'},400)
            con=db(); con.execute('INSERT INTO lessons(user_id,class_date,unit,content,keywords,important,sources,is_correct,is_checked,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',(uid,data['class_date'],str(data.get('unit','')).strip(),data['content'],data.get('keywords',''),data.get('important',''),data.get('sources',''),1 if data['is_correct']=='はい' else 0,1 if data['is_checked']=='はい' else 0,now())); con.commit(); con.close(); return self._json({'ok':True})
        if p.path=='/api/chat':
            q=str(data.get('question','')).strip()
            if not q:return self._json({'error':'質問を入力してください。'},400)
            sid = data.get('session_id')
            if sid is not None and (not isinstance(sid, str) or len(sid) != 32 or any(c not in '0123456789abcdef' for c in sid)):
                return self._json({'error':'会話IDが不正です。'},400)
            ans=clean_chat_answer(ai_reply(uid,q)); con=db(); cur=con.execute('INSERT INTO chats(user_id,question,answer,created_at,session_id) VALUES(?,?,?,?,?)',(uid,q,ans,now(),sid)); con.commit(); cid=cur.lastrowid; con.close(); return self._json({'chat_id':cid,'answer':ans})
        if p.path=='/api/evaluate':
            rating=data.get('rating')
            if rating not in ['正しい','誤り','わからない']:return self._json({'error':'評価が不正です'},400)
            con=db(); con.execute('INSERT INTO evaluations(user_id,chat_id,rating,note,created_at) VALUES(?,?,?,?,?)',(uid,int(data['chat_id']),rating,data.get('note',''),now())); con.commit(); con.close(); return self._json({'ok':True,'needs_relearn':rating=='誤り'})
        if p.path=='/api/relearn':
            correction=str(data.get('correction','')).strip()
            if not correction:return self._json({'error':'正しい情報を入力してください。'},400)
            con=db()
            chat_id=data.get('chat_id')
            if chat_id is not None and not con.execute('SELECT 1 FROM chats WHERE id=? AND user_id=?',(chat_id,uid)).fetchone():
                con.close(); return self._json({'error':'対象のチャットが見つかりません。'},404)
            con.execute('INSERT INTO relearnings(user_id,chat_id,correction,source,created_at,earned_points) VALUES(?,?,?,?,?,10)',(uid,chat_id,correction,str(data.get('source','')).strip(),now()))
            con.commit(); con.close(); return self._json({'ok':True})
        if p.path=='/api/profile':
            con=db(); con.execute('UPDATE profiles SET ai_name=?,personality=?,avatar=? WHERE user_id=?',(data.get('ai_name','AI'),data.get('personality','ハキハキしている情熱ムードメーカー'),data.get('avatar','🤖'),uid)); con.commit(); con.close(); return self._json({'ok':True})
        if p.path=='/api/quiz/result':
            lesson_id = int(data['lesson_id'])
            questions = data.get('questions', [])
            if not isinstance(questions, list):
                return self._json({'error':'問題データが不正です。'},400)
            con=db()
            if not con.execute('SELECT 1 FROM lessons WHERE id=? AND user_id=?', (lesson_id, uid)).fetchone():
                con.close()
                return self._json({'error':'学習記録が見つかりません。'},404)
            submission_id = data.get('submission_id')
            if not isinstance(submission_id, str) or len(submission_id) != 32 or any(c not in '0123456789abcdef' for c in submission_id):
                con.close(); return self._json({'error':'採点IDが不正です。'},400)
            try:
                score, total = int(data['score']), int(data['total'])
                if not 0 <= score <= total <= len(questions): raise ValueError()
                if any(not isinstance(q, dict) for q in questions): raise ValueError()
                if total != sum(q.get('type') == 'choice' for q in questions): raise ValueError()
                if score != sum(q.get('type') == 'choice' and q.get('result') == '正解' for q in questions): raise ValueError()
            except (ValueError, TypeError, KeyError):
                con.close(); return self._json({'error':'採点結果が不正です。'},400)
            earned_points = 5 + score * 5
            con.execute('INSERT INTO quizzes(user_id,lesson_id,score,total,questions,created_at,earned_points,submission_id) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(user_id,submission_id) DO NOTHING',
                        (uid,lesson_id,score,total,json.dumps(questions,ensure_ascii=False),now(),earned_points,submission_id))
            saved = con.execute('SELECT earned_points FROM quizzes WHERE user_id=? AND submission_id=?',(uid,submission_id)).fetchone()
            con.commit(); con.close(); return self._json({'ok':True,'earned_points':saved['earned_points']})
        self._json({'error':'not found'},404)

if __name__=='__main__':
    init_db(); os.chdir(BASE)
    host=os.getenv('HOST','0.0.0.0'); port=int(os.getenv('PORT','8000')); httpd=HTTPServer((host,port),Handler)
    pem=BASE/'server.pem'
    if os.getenv('USE_HTTPS','0')=='1' and pem.exists():
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(certfile=pem); httpd.socket=ctx.wrap_socket(httpd.socket,server_side=True); scheme='https'
    else: scheme='http'
    print(f'Ready: {scheme}://localhost:{port}')
    httpd.serve_forever()