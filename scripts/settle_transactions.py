#!/usr/bin/env python3
"""Settle NBA legs against ESPN final scores, with identity-safe reschedule detection.
Legacy legs remain date-bound. New legs may supply opponent and espnEventId.
A cross-date result is accepted automatically only for the same ESPN event ID
and opponent; otherwise a possible reschedule is logged for manual verification.
"""
from __future__ import annotations
import argparse
import copy
import datetime as dt
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ESPN_URL = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date}&limit=100'
TEAMS = set('ATL BOS BKN CHA CHI CLE DAL DEN DET GSW HOU IND LAC LAL MEM MIA MIL MIN NOP NYK OKC ORL PHI PHX POR SAC SAS TOR UTA WAS'.split())
ALIASES = {'NY':'NYK','GS':'GSW','SA':'SAS','NO':'NOP','UTAH':'UTA','WSH':'WAS','PHO':'PHX','BRK':'BKN'}
LEG_RE = re.compile(r'\b([A-Z]{2,4})(?:\s*([+-])\s*(\d+(?:\.\d+)?))?\b')
PAIR_RE = re.compile(r'\b([A-Z]{2,4})\s+vs\.?\s+([A-Z]{2,4})\b',re.I)
PT = ZoneInfo('America/Los_Angeles')
BJT = ZoneInfo('Asia/Shanghai')

def normalize(x):
    x=str(x or '').upper(); return ALIASES.get(x,x)

def parse_legs(bet):
    legs=[]
    for m in LEG_RE.finditer(bet.upper()):
        team=normalize(m.group(1))
        if team not in TEAMS: raise ValueError(f'Unknown team {m.group(1)!r} in {bet!r}')
        line=float(m.group(3))*(1 if m.group(2)=='+' else -1) if m.group(3) else None
        legs.append({'team':team,'market':'spread' if line is not None else 'moneyline', **({'line':line} if line is not None else {})})
    if not legs or len({x['team'] for x in legs})!=len(legs): raise ValueError(f'Cannot safely parse legs: {bet!r}')
    return legs

def is_final(comp):
    typ=(comp.get('status') or {}).get('type') or {}
    return typ.get('completed') is True and typ.get('name') == 'STATUS_FINAL'

def scoreboard_games(payload, required_date):
    result={}
    for event in payload.get('events',[]):
        for comp in event.get('competitions',[]):
            if not is_final(comp): continue
            raw=comp.get('date') or event.get('date')
            try:
                start=dt.datetime.fromisoformat(raw.replace('Z','+00:00'))
                if start.tzinfo is None: continue
            except (ValueError,TypeError,AttributeError): continue
            # Ledger dates use Pacific time, not UTC. Never attach a game to the wrong date bucket.
            if start.astimezone(PT).date().isoformat()!=required_date: continue
            teams={}
            for contender in comp.get('competitors',[]):
                code=normalize(contender.get('team',{}).get('abbreviation'))
                try: score=int(float(contender.get('score')))
                except (ValueError,TypeError,OverflowError): continue
                if code in TEAMS: teams[code]=score
            if len(teams)==2:
                for code,score in teams.items():
                    opp,opp_score=next((k,v) for k,v in teams.items() if k!=code)
                    if code in result: raise ValueError(f'Duplicate final game for {code} on {required_date}')
                    result[code]={'score':score,'opponent':opp,'oppScore':opp_score,'eventId':event.get('id'),'date':required_date,'start':start.isoformat(),'final':True}
    return result

def grade_leg(leg,games):
    game=games.get(leg['team'])
    if not game:return None
    margin=game['score']-game['oppScore']
    if leg['market']=='moneyline': return 'win' if margin>0 else ('loss' if margin<0 else 'push')
    if leg['market']=='spread':
        adjusted=margin+leg['line']
        return 'win' if adjusted>0 else ('loss' if adjusted<0 else 'push')
    if leg['market']=='total':
        points=game['score']+game['oppScore']
        adjusted=points-leg['line'] if leg['side']=='over' else leg['line']-points
        return 'win' if adjusted>0 else ('loss' if adjusted<0 else 'push')
    raise ValueError(f'Unknown market: {leg}')

def leg_date(leg,record):
    day=leg.get('gameDate') or record['usDate']
    if not isinstance(day,str) or dt.date.fromisoformat(day).isoformat()!=day:
        raise ValueError(f'Invalid gameDate {day!r} for order #{record.get("id")}')
    return day

def opponent_for(leg,record):
    if leg.get('opponent'):
        opp=normalize(leg['opponent'])
        if opp not in TEAMS or opp==leg['team']: raise ValueError(f'Invalid opponent {opp}')
        return opp
    # Historical notes contain RH matchups. Only infer when the opponent is unique.
    team=leg['team']; opponents=set()
    for a,b in PAIR_RE.findall(record.get('note') or ''):
        a,b=normalize(a),normalize(b)
        if a not in TEAMS or b not in TEAMS or a==b: continue
        if a==team: opponents.add(b)
        if b==team: opponents.add(a)
    return next(iter(opponents)) if len(opponents)==1 else None

def matches(game,opponent,event_id):
    return bool(game and (not opponent or game['opponent']==opponent) and
                (not event_id or str(game.get('eventId'))==str(event_id)))

def result_status(results):
    if 'push' in results:return 'review'
    if 'loss' in results:return 'loss'
    if results and all(x=='win' for x in results):return 'win'
    return 'pending'

def grade_record(record,games):
    """Legacy helper: date/team lookup with optional explicit identity checks."""
    legs=record.get('legs') or parse_legs(record['bet'])
    dated=bool(games) and all(isinstance(v,dict) and 'score' not in v for v in games.values())
    results=[]
    for leg in legs:
        g=(games.get(leg_date(leg,record),{}) if dated else games).get(leg['team'])
        results.append(grade_leg(leg,{leg['team']:g}) if matches(g,opponent_for(leg,record),leg.get('espnEventId')) else None)
    return result_status(results),results

def fetch_scoreboard(day,fixtures=None,retries=3):
    if fixtures is not None:
        fixture=fixtures/f'{day}.json'
        if not fixture.exists():return {'events':[]}
        return json.loads(fixture.read_text(encoding='utf-8'))
    for attempt in range(retries):
        try:
            req=urllib.request.Request(ESPN_URL.format(date=day.replace('-','')), headers={'User-Agent':'Mozilla/5.0 (compatible; XiaowangLedger/1.0)','Accept':'application/json'})
            with urllib.request.urlopen(req,timeout=25) as resp:return json.load(resp)
        except Exception:
            if attempt==retries-1:raise
            time.sleep(2*(attempt+1))

def resolve_game(leg,record,get_games):
    day=leg_date(leg,record); team=leg['team']; opp=opponent_for(leg,record); eid=leg.get('espnEventId')
    game=get_games(day).get(team)
    if matches(game,opp,eid):return game
    # For legacy rows without any opponent or stable ID, no cross-date match is safe.
    if not opp and not eid:return None
    candidates=[]
    for offset in (-1,1):
        other=(dt.date.fromisoformat(day)+dt.timedelta(days=offset)).isoformat()
        try: candidate=get_games(other).get(team)
        except Exception as exc:
            print(f'::warning::Adjacent scoreboard {other} unavailable: {exc}');continue
        if matches(candidate,opp,eid):candidates.append(candidate)
    if len(candidates)==1 and eid and opp:
        return candidates[0]
    if candidates:
        msg=', '.join(f'{x["date"]} {team} vs {x["opponent"]} ESPN event {x["eventId"]}' for x in candidates)
        print(f'::warning::POSSIBLE RESCHEDULE #{record["id"]}: {day} -> {msg}; verify RH event identity before changing dates')
    return None

def update(db,fixtures=None):
    pending=[r for r in db['records'] if r.get('status')=='pending']
    cache={}
    def get_games(day):
        if day not in cache:
            cache[day]=scoreboard_games(fetch_scoreboard(day,fixtures),day)
            print(f'{day}: {len(cache[day])//2} final games found')
        return cache[day]
    # Preserve old behavior: fail before mutating if a required primary scoreboard fails.
    dates=sorted({leg_date(leg,r) for r in pending for leg in (r.get('legs') or parse_legs(r['bet']))})
    for day in dates:get_games(day)
    modified=0
    for r in pending:
        working=copy.deepcopy(r)
        try:
            legs=working.get('legs') or parse_legs(working['bet']); working['legs']=legs
            games=[resolve_game(l,working,get_games) for l in legs]
            moved=[i for i,(l,g) in enumerate(zip(legs,games)) if g and g['date']!=leg_date(l,working)]
            if moved:
                # Recalculate the earliest Pacific/Beijing date only with all start times known.
                if not all(games):
                    print(f'::warning::#{r["id"]}: verified moved leg; waiting for all leg dates before changing archive date');continue
                for i in moved:
                    l,g=legs[i],games[i]; l.setdefault('originalGameDate',leg_date(l,working));l['gameDate']=g['date'];l['opponent']=g['opponent']
                    print(f'RESCHEDULE #{r["id"]} {l["team"]}: {l["originalGameDate"]} -> {g["date"]}')
                earliest=min(dt.datetime.fromisoformat(g['start']) for g in games)
                working['usDate']=earliest.astimezone(PT).date().isoformat()
                working['beijingDate']=earliest.astimezone(BJT).date().isoformat()
            results=[grade_leg(l,{l['team']:g}) if g else None for l,g in zip(legs,games)]
            new_status=result_status(results)
        except (ValueError,KeyError,TypeError) as exc:
            print(f'REVIEW #{r.get("id")}: {exc}',file=sys.stderr);continue
        if new_status=='pending':
            print(f'PENDING #{r["id"]} {r["bet"]}: {results}')
        elif new_status=='review':
            working['status']='review';working['settlementNote']='Push / void requires RH verification'
        else:
            working['legResults']=results
            working['resultSource']='ESPN scoreboard (final scores by each leg gameDate; event identity checked when available); verify special RH settlement rules'
            if new_status=='loss':working.update(status='loss',payout=0)
            else:
                stake,net=working.get('stake'),working.get('profitIfWin')
                if stake is None or net is None:working.update(status='win_needs_amount',payout=None)
                else:working.update(status='win',payout=round(float(stake)+float(net),2))
            print(f'SETTLED #{r["id"]} {r["bet"]}: {working["status"]}, payout={working["payout"]}')
        if working!=r:r.update(working);modified+=1
    return modified

def main():
    p=argparse.ArgumentParser();p.add_argument('--file',default='transactions.json');p.add_argument('--fixtures',type=Path);p.add_argument('--dry-run',action='store_true');args=p.parse_args()
    path=Path(args.file);db=json.loads(path.read_text(encoding='utf-8'));changed=update(db,args.fixtures)
    if changed and not args.dry_run:path.write_text(json.dumps(db,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(f'Updated records: {changed}, dry_run={args.dry_run}')

if __name__=='__main__':main()
