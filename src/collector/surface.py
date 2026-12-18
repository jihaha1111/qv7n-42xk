"""Only the visible, attributable part of a result or an already open public page."""

import re

from .model import handle, target

# No extra navigation, form interaction or hidden document data. Test hit targets
# for individual text nodes to exclude covered and offscreen content.
PUBLIC_HEADER = r"""owner => {
 const blocked = 'nav,aside,footer,form,dialog,[role="dialog"],[aria-modal="true"],[inert],[aria-hidden="true"],[hidden],article,[role="article"]';
 const onScreen = r => r.width>0 && r.height>0 && r.right>0 && r.left<innerWidth && r.top<innerHeight && r.bottom>0;
 const rendered = el => el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
 if ([...document.querySelectorAll('dialog[open],[aria-modal="true"],[role="dialog"]')].some(el=>rendered(el)&&onScreen(el.getBoundingClientRect())))return {state:"dialog"};
 const clean = t => t.normalize("NFKC").replace(/[\u200b-\u200f\ufeff]/g,"").trim();
 const lines=[];
 const walk=document.createTreeWalker(document.querySelector('main,[role="main"]')||document.body,NodeFilter.SHOW_TEXT);
 let n, count=0;
 while ((n=walk.nextNode()) && count++<1800 && lines.length<80){
    const el=n.parentElement;
    if(!el || el.closest(blocked+',script,style,time,[role="button"],button,a[href*="/post/"]')) continue;
    const t=clean(n.textContent);
    if(!t || !rendered(el))continue;
    const range=document.createRange(); range.selectNodeContents(n);
    const rects=[...range.getClientRects()].filter(r=>r.width>0&&r.height>0);
    if(!rects.length || !rects.every(r=>{
        if(!onScreen(r)||r.left<0 || r.right>innerWidth || r.top<0 || r.bottom>innerHeight)return false;
        return [0.1,0.5,0.9].every(k=>el.contains(document.elementFromPoint(r.left+r.width*k,r.top+r.height/2)))
    })) continue;
    lines.push({t:t.slice(0,300),head:!!el.closest('h1,h2,[role="heading"]'),bio:!!el.closest('[itemprop="description"],[data-testid*="bio"]')});
 }
 const isOwner=t=>t.replace(/^@/,'').toLowerCase()===owner;
 const ix=lines.findIndex((x,i)=>isOwner(x.t)&&i>0&&i<14&&lines[i-1].head&&!isOwner(lines[i-1].t));
 if(ix<0)return {state:"not_visible"};
 const name=lines[ix-1].t;
 if(name.length>100 || /login|log in|sign up|로그인|가입|@/i.test(name))return {state:"not_visible"};
 let bio=[],bounded=false;
 for(const x of lines.slice(ix+1,ix+16)){
   if(x.head || isOwner(x.t)|| /(?:^|\s)(?:login|log in|sign up|로그인|가입|threads|스레드|답글|replies)(?:\s|$)/i.test(x.t))break;
   if(/(?:팔로워|followers?\b)/i.test(x.t)){bounded=true;break}
   bio.push(x);
 }
 return {state:'visible',name,bio:bio.filter(x=>x.bio||bounded).map(x=>x.t).join(' ').slice(0,550)};
}"""


def result_hint(row, name):
    """A post headline, an alias alone or a conflicting label cannot identify a profile."""
    suffix = re.search(r"\(@([a-zA-Z0-9_.]{1,30})\)\s*$", row.get("title", ""))
    if not suffix:
        return None
    try:
        if handle(suffix[1]) != name or handle(row["user"]) != name:
            return None
        if row.get("href"):
            if target(row["href"]) != (name, None):
                return None
        elif not row.get("paired"):
            return None
    except (KeyError, ValueError):
        return None
    title = row["title"][: suffix.start()].strip()
    excerpt = row.get("excerpt", "").strip()
    if not title or len(title) > 128 or "@" in title or row.get("post"):
        return None
    if excerpt.startswith(title):
        excerpt = excerpt[len(title) :].strip()
    return dict(user=name, name=title, bio=excerpt[:480])


def visible_record(doc, name):
    row = {"user": name, "status": "unverified"}
    if doc.get("state") == "visible" and doc.get("name"):
        row.update(status="ok", name=doc["name"], bio=doc.get("bio", ""))
    return row
