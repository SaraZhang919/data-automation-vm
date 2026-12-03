import argparse
import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from .core import DATA_ID,LAUNCH,SITE,LANGS,digest,stamp,load_local_env,parse_properties,daily_window,previous_week,previous_month,language
from .core import parse_ga4_channels
from .storage import google_session,Sheets
from .analytics import Analytics,collect_ga,collect_gsc,collect_business_events,collect_ai_traffic
from .technical import PublicSite,sitemap_collect,check_pages,sf_import,clarity_collect
from .reporting import initialise_config,metric_findings,reconcile_issues,generate_report
from .seo import seo_findings
from .pages import priority_urls
from .inspection import select_inspection_urls
from .inspection_history import merge_observation, seed_observations
from .inspection_execution import inspect_one as inspect_observation, provenance
from .referral import collect_referral

def parse_manual_page_urls(value):
    # Split before the next complete link so commas inside URLs are preserved.
    parts = re.split(r'[\r\n]+|,\s*(?=https?://)', value, flags=re.IGNORECASE)
    urls = list(dict.fromkeys(part.strip() for part in parts if part.strip()))
    for index, url in enumerate(urls, 1):
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.netloc
                or any(char.isspace() for char in url) or language(url) is None):
            raise ValueError(f'URL {index} must be a full iBoomto content URL.')
    return urls

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--mode',choices=['daily','weekly-preview','monthly','manual','deep','report-only'],default='daily')
    p.add_argument('--env-file');p.add_argument('--write',action='store_true');p.add_argument('--no-ai',action='store_true')
    p.add_argument('--start');p.add_argument('--end');p.add_argument('--language',choices=['all',*LANGS],default='all')
    p.add_argument('--source',choices=['all','ga','gsc','technical','sf','clarity'],default='all')
    p.add_argument('--first-user-channel', default='all',
                   help='Filter manual GA4 results by a comma-separated list of first-user channels')
    p.add_argument('--report-granularity', choices=['total', 'daily'], default='total',
                   help='Choose whole-range totals or daily rows for manual results')
    p.add_argument('--url', default='', help='Exact URL, or comma-separated URLs in manual mode')
    p.add_argument('--prefix',default='');p.add_argument('--question',default='');p.add_argument('--force',action='store_true')
    p.add_argument('--output',default='runtime/latest.json')
    args=p.parse_args()
    if args.env_file:load_local_env(args.env_file)
    if args.mode=='manual' and (not args.start or not args.end):p.error('manual requires --start and --end')
    try:
        channels = parse_ga4_channels(args.first_user_channel)
    except ValueError as exc:
        p.error(str(exc))
    if args.mode != 'manual' and channels:
        p.error('--first-user-channel requires manual mode')
    if args.mode != 'manual' and args.report_granularity == 'daily':
        p.error('--report-granularity daily requires manual mode')
    if args.start and args.end and args.start>args.end:p.error('start must not exceed end')
    if args.mode == 'manual':
        try:
            manual_urls = parse_manual_page_urls(args.url)
        except ValueError as exc:
            p.error(str(exc))
    elif args.url and language(args.url) is None:
        p.error('URL must be an iBoomto content URL')
    if args.prefix and not args.prefix.startswith('/'):p.error('prefix must start with /')
    if args.no_ai:os.environ.pop('OPENAI_API_KEY',None)
    now=datetime.now(timezone.utc);today=now.astimezone(ZoneInfo('Asia/Tokyo')).date()
    run_id=os.environ.get('GITHUB_RUN_ID',digest([stamp(),args.mode]));statuses=[];findings=[];checked=set();refreshed_periods=set()
    from .api_usage import METER
    METER.reset(run_id)
    # Retain a local quota audit even if collection aborts before the final Sheets write.
    import atexit
    def save_api_audit():
        path=Path('runtime/api-usage.json');path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps({'run_id':run_id,'api_usage':METER.rows()},ensure_ascii=False),encoding='utf-8')
    atexit.register(save_api_audit)
    session=google_session();store=Sheets(session,os.environ.get('IBOOMTO_SHEET_ID',DATA_ID),args.write)
    report_id=os.environ.get('IBOOMTO_REPORT_SHEET_ID')
    report=Sheets(session,report_id,args.write) if report_id else None
    props=parse_properties(store.read('Properties'));api=Analytics(session)
    initialise_config(store)

    def task(name,fn):
        started=stamp()
        try:
            result=fn() or {};status=result.get('status','success')
            detail=result
        except Exception as exc:
            status='failed';detail={'error_type':type(exc).__name__,'message':str(exc) if type(exc).__name__ in ('ApiFailure','ValueError') else 'See local diagnostics'}
        row={'id':name,'source':name,'status':status,'started_at':started,'finished_at':stamp(),'run_id':run_id,'detail':detail}
        statuses.append(row);store.upsert('Run Status',[{**row,'id':digest([run_id,name])}])
        if args.write and args.mode!='deep':store.flush()
        print(json.dumps({'source':name,'status':status},ensure_ascii=False),flush=True)
        return status

    def period(source,start,end,kind,preview=False):
        if end<LAUNCH:return
        group=props if source=='GA4' else [{'language':'all','id':'GSC'}]
        for prop in group:
            key=digest([source,prop['id'],str(start),str(end),kind])
            prior=next((r for r in store.read('Period Status') if r.get('id')==key),None)
            if prior and prior.get('status') in ('final','mature','partial_launch') and not args.force:continue
            store.upsert('Period Status',[{'id':key,'source':source,'property':prop['id'],'period':kind,'start':str(start),'end':str(end),'status':'pending','updated_at':stamp()}])
            def run_period(prop=prop,key=key):
                result=collect_ga(api,store,prop,start,end,now,kind) if source=='GA4' else collect_gsc(api,store,start,end,kind)
                if source=='GA4':
                    if kind in ('weekly','monthly'):
                        collect_referral(api,store,prop,start,end,now,kind)
                    collect_business_events(api,store,prop,start,end,now,kind)
                    collect_ai_traffic(api,store,prop,start,end,now,kind)
                store.upsert('Period Status',[{'id':key,'source':source,'property':prop['id'],'period':kind,'start':str(start),'end':str(end),'status':result['status'],'updated_at':stamp()}])
                refreshed_periods.add(kind)
                return result
            task(source+' '+kind+' '+prop['language'],run_period)

    if args.mode=='manual':
        start=date.fromisoformat(args.start);end=date.fromisoformat(args.end)
        length=(end-start).days+1
        manual_period = 'daily' if args.report_granularity == 'daily' else 'manual'
        ranges = [('baseline', start-timedelta(days=length), start-timedelta(days=1)), ('current', start, end)]
        for index, exact in enumerate(manual_urls or [''], 1):
            selected_language = args.language
            if selected_language == 'all' and (exact or args.prefix):
                selected_language = language(exact or args.prefix)
            label = f' [URL {index}]' if len(manual_urls) > 1 else ''
            for role, first, last in ranges:
                if last < LAUNCH:
                    continue
                if args.source in ('all', 'ga'):
                    for prop in props:
                        if selected_language in ('all', prop['language']):
                            task(f"Manual GA4 {prop['language']} {role}{label}",
                                 lambda prop=prop, first=first, last=last, exact=exact: collect_ga(
                                     api, store, prop, first, last, now, manual_period, exact, args.prefix,
                                     manual=True, first_user_channel=args.first_user_channel))
                if args.source in ('all', 'gsc'):
                    task(f'Manual GSC {role}{label}',
                         lambda first=first, last=last, exact=exact, lang=selected_language: collect_gsc(
                             api, store, first, last, manual_period, lang, exact, args.prefix, manual=True))
    elif args.mode not in ('deep','report-only'):
        if args.mode=='daily':
            if args.source in ('all','ga'):
                for prop in props:
                    if args.language not in ('all',prop['language']):continue
                    def ga_job(prop=prop):
                        start,end=daily_window(now,api.ga_timezone(prop['id']))
                        if args.start:start=max(LAUNCH,date.fromisoformat(args.start))
                        if args.end:end=date.fromisoformat(args.end)
                        result=collect_ga(api,store,prop,start,end,now)
                        result['referral']=collect_referral(api,store,prop,start,end,now)
                        return result
                    task('GA4 '+prop['language'],ga_job)
                    def business_job(prop=prop):
                        start,end=daily_window(now,api.ga_timezone(prop['id']))
                        if args.start:start=max(LAUNCH,date.fromisoformat(args.start))
                        if args.end:end=date.fromisoformat(args.end)
                        return collect_business_events(api,store,prop,start,end,now)
                    task('Business events '+prop['language'],business_job)
                    def ai_traffic_job(prop=prop):
                        start,end=daily_window(now,api.ga_timezone(prop['id']))
                        if args.start:start=max(LAUNCH,date.fromisoformat(args.start))
                        if args.end:end=date.fromisoformat(args.end)
                        return collect_ai_traffic(api,store,prop,start,end,now)
                    task('AI traffic '+prop['language'],ai_traffic_job)
            if args.source in ('all','gsc'):
                def gsc_job():
                    api.gsc_access();start,end=daily_window(now,'America/Los_Angeles')
                    return collect_gsc(api,store,date.fromisoformat(args.start) if args.start else start,date.fromisoformat(args.end) if args.end else end,lang=args.language)
                task('GSC',gsc_job)
            if args.source in ('all','sf'):
                def sf_job():
                    items,status=sf_import(session,store,now);findings.extend(items);return status
                task('Screaming Frog',sf_job)
            if args.source in ('all','technical'):
                web=PublicSite();sitemap_urls=[]
                def sitemap_job():
                    urls,complete=sitemap_collect(store,web);sitemap_urls.extend(urls)
                    return {'status':'success' if complete else 'partial','urls':len(urls)}
                task('Sitemap',sitemap_job)
                def checks_job():
                    items,successful=check_pages(store,web,sitemap_urls,now);findings.extend(items);checked.update(successful)
                    return {'status':'success','checked':len(successful)}
                task('Technical checks',checks_job)
                def inspect_job():
                    seeded,history=seed_observations(store.read('URL Inspection'))
                    old={r['url']:r for r in seeded}
                    priority=priority_urls(store)
                    # Each language has its own 30-URL rotation (270 total by default).
                    limit=int(os.environ.get('IBOOMTO_INSPECTION_PER_LANGUAGE_LIMIT','30'))
                    urls=select_inspection_urls((r['url'] for r in sitemap_urls),old,priority,limit)
                    records=[];failed=0
                    worker=threading.local()
                    def inspect_one(u):
                        try:
                            if not hasattr(worker,'api'):worker.api=Analytics(google_session())
                            return inspect_observation(worker.api,u,provenance(run_id))
                        except Exception as e:return {'id':u,'url':u,'checked_at':stamp(),'api_status':'failed','error_type':type(e).__name__,**provenance(run_id)}
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        for future in as_completed([pool.submit(inspect_one,u) for u in urls]):
                            current=future.result()
                            row,event=merge_observation(old.get(current['url'],{}),current)
                            row['observation_tracking_version']='v1'
                            records.append(row)
                            if event:history.append(event)
                            if row['api_status']=='failed':failed+=1
                    store.upsert('URL Inspection',seeded+records)
                    store.upsert('URL Inspection History',history)
                    return {'status':'partial' if failed else 'success','checked':len(records),'failed':failed}
                task('URL Inspection',inspect_job)
            if args.source in ('all','clarity'):
                task('Clarity',lambda:clarity_collect(store,os.environ.get('CLARITY_API_TOKEN'),now,api))
            # Period refreshes are source-independent and retry pending periods on daily runs.
            if args.source=='all':
                start,end=previous_week(today)
                if today.weekday() in (1,2,3,4,5):
                    period('GA4',start,end,'weekly');period('GSC',start,end,'weekly')
                if today.day>=4:
                    start,end=previous_month(today)
                    period('GA4',start,end,'monthly');period('GSC',start,end,'monthly')
                pending=list(store.read('Period Status'))
                for r in pending:
                    if r.get('status') not in ('mature','final','partial_launch'):
                        period(r['source'],date.fromisoformat(r['start']),date.fromisoformat(r['end']),r['period'])
        if args.mode=='weekly-preview':
            start,end=previous_week(today);period('GA4',start,end,'weekly',True)
            if end-timedelta(days=55)>=LAUNCH:
                for offset in (28,0):
                    re=end-timedelta(days=offset);rs=re-timedelta(days=27)
                    period('GA4',rs,re,'rolling28');period('GSC',rs,re,'rolling28')
        if args.mode=='monthly':
            start,end=previous_month(today);period('GA4',start,end,'monthly');period('GSC',start,end,'monthly')
    if args.mode not in ('manual','deep','report-only'):
        task('Website logs',lambda:{'status':'not_configured','detail':'Awaiting website access-log archive; installer logs excluded'})
    if args.mode=='report-only':
        latest_status={}
        for row in store.read('Run Status'):
            name=row.get('source','')
            if 'Report' in name:continue
            if name not in latest_status or row.get('finished_at','')>latest_status[name].get('finished_at',''):latest_status[name]=row
        statuses.extend(latest_status.values())
        findings.extend(store.read('Technical Findings'));findings.extend(seo_findings(store))
    if args.mode=='daily':
        if args.source not in ('all','technical'):findings.extend(store.read('Technical Findings'))
        findings.extend(seo_findings(store))
        from .maintenance import maintain
        task('Storage maintenance',lambda:maintain(store,today))
    store.flush()
    if report and args.mode!='manual':
        def rules_job():
            new=metric_findings(store);findings.extend(new);return {'status':'success','findings':len(new)}
        task('Metric rules',rules_job)
        from .core import issue
        for r in statuses:
            if r['status']=='failed' and r['source'].startswith(('GA4 ','GSC','Business events')):
                findings.append(issue('collection_failed',r['source'],'red',r['detail'],r['finished_at'],'Run Status'))
        issues=reconcile_issues(report,findings,checked,store)
        kind={'weekly-preview':'weekly_preview','monthly':'monthly','deep':'deep'}.get(args.mode,'daily')
        if args.mode!='manual':
            selection={'start':args.start,'end':args.end,'language':args.language,'url':args.url,'prefix':args.prefix}
            task('Report',lambda:generate_report(store,report,statuses,issues,run_id,today,kind,args.question,args.force,selection))
            if args.mode=='daily':
                for cycle in ('weekly','monthly'):
                    if cycle in refreshed_periods:
                        task(cycle.title()+' Report',lambda cycle=cycle:generate_report(store,report,statuses,issues,run_id,today,cycle,force=args.force))
            from .guide import update_guide
            update_guide(store,report)
        report.upsert('Data Status',statuses);report.flush()
    elif args.mode!='manual':task('Report',lambda:{'status':'not_configured','detail':'IBOOMTO_REPORT_SHEET_ID missing'})
    store.flush()
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    api_usage=METER.rows()
    output.write_text(json.dumps({'run_id':run_id,'mode':args.mode,'statuses':statuses,'api_usage':api_usage,'tables':{k:len(v) for k,v in store.cache.items()}},ensure_ascii=False,indent=2),encoding='utf-8')
    store.upsert('API Usage',api_usage);store.flush()
    if any(s['status']=='failed' for s in statuses):sys.exit(1)

if __name__=='__main__':main()
