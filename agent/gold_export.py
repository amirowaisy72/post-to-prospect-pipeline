"""Step 3a: make a labeling page from YOUR real data (read-only).

    python gold_export.py

It asks what kind of people you want, picks ~50 real people
(some likely, some random), and writes gold_label.html. Open it,
mark each person Good / Not a lead, press Save, and put the downloaded
gold_labels.json in this agent folder.
"""
import html
import json
import random
import re
import sys
import webbrowser
from pathlib import Path

import analysis_engine as E
import db

N_LIKELY, N_RANDOM = 22, 28
STOP = set("the a an of to for and or in on with who people person that is are need needs want wants looking look find get".split())


def main():
    default = "People who need help or guidance with YouTube (growing, monetizing, automating)"
    crit = input(f"Who are you looking for?\n(Enter = {default})\n> ").strip() or default
    with db._connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources").fetchall()]
        own = {(r["facebook_name"] or "").strip().lower() for r in conn.execute("SELECT facebook_name FROM accounts").fetchall()}
    people, stats = E.build_people(db, ids, "")
    cand = [p for p in people.values() if not E._is_trivial(p) and p["name"].strip().lower() not in own]
    print(f"{len(cand)} people with real text ({stats['posts']} posts, {stats['comments']} comments, {stats['replies']} replies)")
    toks = {t for t in re.findall(r"\w+", crit.lower()) if t not in STOP and len(t) > 2}

    def overlap(p):
        words = set(re.findall(r"\w+", " ".join(i["text"] for i in p["items"]).lower()))
        return len(words & toks)

    rnd = random.Random(7)
    cand.sort(key=lambda p: (-overlap(p), p["key"]))
    likely = cand[:N_LIKELY]
    rest = [p for p in cand[N_LIKELY:]]
    rnd.shuffle(rest)
    pick = likely + rest[:N_RANDOM]
    rnd.shuffle(pick)
    data = [
        {"key": p["key"], "name": p["name"], "url": p["url"], "text": E.dossier(p, 1200, 400)}
        for p in pick
    ]
    payload = json.dumps({"criteria": crit, "people": data}).replace("</", "<\\/")
    Path("gold_label.html").write_text(PAGE.replace("__DATA__", payload), encoding="utf-8")
    print(f"Done: {len(data)} people -> gold_label.html")
    try:
        webbrowser.open(Path("gold_label.html").resolve().as_uri())
    except Exception:
        pass


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Label people</title>
<style>
body{font-family:system-ui,sans-serif;background:#0b1118;color:#e8edf2;margin:0;padding:24px;max-width:820px;margin:auto}
h1{font-size:20px}.q{background:#16202b;border-radius:10px;padding:12px 16px;margin:12px 0}
.card{background:#16202b;border:2px solid #263444;border-radius:12px;padding:16px;margin:14px 0}
.card.yes{border-color:#2e9e5b}.card.no{border-color:#b04a4a}.card.skip{border-color:#8a7a2e}
pre{white-space:pre-wrap;font:14px/1.5 system-ui;margin:10px 0;color:#cfd8e0}
a{color:#f08a3c}button{padding:9px 16px;border-radius:8px;border:0;margin-right:8px;font-size:14px;cursor:pointer}
.y{background:#2e9e5b;color:#fff}.n{background:#b04a4a;color:#fff}.s{background:#444c55;color:#fff}
#bar{position:sticky;top:0;background:#0b1118;padding:10px 0;z-index:5}
.save{background:#f08a3c;color:#000;font-weight:700}
</style></head><body>
<div id="bar"><b id="cnt"></b> <button class="save" onclick="save()">Save labels (download)</button></div>
<h1>Is this person a good lead?</h1>
<div class="q"><b>Looking for:</b> <span id="crit"></span></div>
<p>Read what the person wrote. <b>Good lead</b> = really needs/wants this and could be contacted.
<b>Not a lead</b> = promo/spam, just "Yes", gives advice, unrelated, or not a real need. Not sure? Skip.</p>
<div id="list"></div>
<script>
const D=__DATA__;const K='lh-gold-'+D.criteria;let L={};try{L=JSON.parse(localStorage[K]||'{}')}catch(e){}
document.getElementById('crit').textContent=D.criteria;
const list=document.getElementById('list');
D.people.forEach((p,i)=>{const c=document.createElement('div');c.className='card';c.id='c'+i;
c.innerHTML='<b>'+(i+1)+'. </b><a target="_blank" rel="noreferrer"></a><pre></pre>'+
'<button class="y">Good lead</button><button class="n">Not a lead</button><button class="s">Skip</button>';
c.querySelector('a').textContent=p.name||'(no name)';c.querySelector('a').href=p.url;c.querySelector('pre').textContent=p.text;
const set=v=>{L[p.key]=v;localStorage[K]=JSON.stringify(L);paint()};
c.querySelector('.y').onclick=()=>set('yes');c.querySelector('.n').onclick=()=>set('no');c.querySelector('.s').onclick=()=>set('skip');
list.appendChild(c)});
function paint(){let n=0;D.people.forEach((p,i)=>{const v=L[p.key];document.getElementById('c'+i).className='card '+(v||'');if(v)n++});
document.getElementById('cnt').textContent=n+' / '+D.people.length+' done'}
function save(){const b=new Blob([JSON.stringify({criteria:D.criteria,labels:L},null,1)],{type:'application/json'});
const a=document.createElement('a');a.href=URL.createObjectURL(b);a.download='gold_labels.json';a.click()}
paint();
</script></body></html>"""

if __name__ == "__main__":
    main()
