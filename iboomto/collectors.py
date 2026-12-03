"""Bounded page acquisition, explicit scopes and shared period schemas."""
import json
from datetime import date, timedelta
from urllib.parse import urlsplit
from .core import SITE, LANGS, LAUNCH, days, digest, stamp, language, parse_ga4_channels
from .pages import registry, page_fields, pure_url, selected_pages, TOP_PAGES, TOP_QUERIES

HOST='www.iboomto.com'
SCOPE_VERSION='production-host-v2'

def day(value):
    return date.fromisoformat(str(value))

def scope(exact='',prefix='',ga=False,first_user_channel='all'):
    fields = {'exact': exact, 'prefix': prefix}
    if ga:
        fields.update(hostname=HOST, match='EXACT', version=SCOPE_VERSION)
    if first_user_channel != 'all':
        fields['first_user_channel'] = first_user_channel
    return json.dumps(fields, sort_keys=True)

def table(source,suffix):
    return source+' '+('Site' if suffix=='Daily' else suffix)

def append_filter(filters,field,values):
    filters['andGroup']['expressions'].append({'filter':{'fieldName':field,'inListFilter':{'values':sorted(values)}}})
    return filters

def previous_range(start,end,period):
    if period=='monthly':
        e=start-timedelta(days=1);return e.replace(day=1),e
    return start-(end-start)-timedelta(days=1),start-timedelta(days=1)

def save(store,tab,packed,partition,metrics):
    from .analytics import metric_changed
    if tab in ('GA4 Landing Pages','GSC Pages'):
        for row in packed:row.pop('subfolder',None)
    old={r.get('id'):r for r in store.read(tab)};revisions=[]
    for r in packed:
        before=old.get(r['id'])
        if before and metric_changed(before,r,metrics):
            revisions.append({'id':digest([r['id'],r['collected_at']]),'record_id':r['id'],'source':tab,'date':r['end'],
                'old_metrics':{k:before.get(k) for k in metrics},'new_metrics':{k:r.get(k) for k in metrics},'revised_at':r['collected_at']})
    store.upsert('Data Revisions',revisions)
    store.upsert(tab,packed,replace_where=partition)

def collect_ga(api,store,prop,start,end,now,period='daily',exact='',prefix='',manual=False,*,first_user_channel='all'):
    from .analytics import ga_filter,ga_quality,GA_METRICS
    if end<LAUNCH:return {'rows':0,'status':'prelaunch'}
    channels = parse_ga4_channels(first_user_channel)
    channel_label = ', '.join(channels) or 'all'
    tz=api.ga_timezone(prop['id']);qstart=max(start,LAUNCH);pages=registry(store);lg=prop['language']
    scoped=scope(exact,prefix,True,channel_label);total=0

    def channel_filtered(filters):
        if not channels:
            return filters
        channel_filter = {'fieldName': 'firstUserDefaultChannelGroup'}
        if len(channels) == 1:
            channel_filter['stringFilter'] = {
                'matchType': 'EXACT', 'value': channels[0], 'caseSensitive': True}
        else:
            channel_filter['inListFilter'] = {'values': list(channels), 'caseSensitive': True}
        filters['andGroup']['expressions'].append({'filter': channel_filter})
        return filters

    specs=[('Daily',[],GA_METRICS),('Channels',['sessionDefaultChannelGroup'],GA_METRICS),
           ('Landing Pages',['landingPage'],['sessions','activeUsers','totalUsers','engagementRate','keyEvents']),
           ('Events',['eventName'],['eventCount','totalUsers'])]
    for suffix,dims,metrics in specs:
        filters=channel_filtered(ga_filter(exact,prefix));selected={}
        if suffix=='Landing Pages':
            def top(rs,re):
                if re<LAUNCH:return []
                if not channels:
                    f=append_filter(ga_filter(),'sessionDefaultChannelGroup',['Organic Search'])
                else:
                    f=channel_filtered(ga_filter(prefix=prefix))
                ranked,_=api.ga(prop['id'],max(LAUNCH,rs),re,['landingPage'],['activeUsers'],f,limit=TOP_PAGES,order='activeUsers')
                return [SITE+r['landingPage'] for r in ranked if r['landingPage'].startswith('/')]
            if exact:
                selected={pure_url(exact):'manual_query'}
            else:
                ps,pe=previous_range(start,end,period)
                selected=selected_pages(top(qstart,end),pages,lg,top(ps,pe) if period!='daily' else ())
            if prefix:selected={u:v for u,v in selected.items() if urlsplit(u).path.startswith(prefix)}
            rows=[];meta={}
            paths=[urlsplit(u).path for u in selected]
            for offset in range(0,len(paths),100):
                f=channel_filtered(append_filter(ga_filter(),'landingPage',paths[offset:offset+100]))
                batch,meta=api.ga(prop['id'],qstart,end,(['date'] if period=='daily' else [])+dims,metrics,f)
                rows+=batch
        else:
            rows,meta=api.ga(prop['id'],qstart,end,(['date'] if period=='daily' else [])+dims,metrics,filters)
        packed=[]
        for raw in rows:
            row=dict(raw);d=day(row.pop('date')) if period=='daily' else end;rs=d if period=='daily' else start
            dim={k:row.pop(k) for k in dims}
            rec={'source':'GA4','property':prop['id'],'language':lg,'period':period,'start':str(rs),'end':str(d),
                 'timezone':tz,'quality':ga_quality(meta,d,tz,now,rs),'data_status':'returned','dimensions':json.dumps(dim,sort_keys=True),
                 **row,'collected_at':stamp(),'metadata':meta,'scope':scoped,'hostname_filter':'hostName EXACT '+HOST,'scope_version':SCOPE_VERSION}
            if suffix=='Landing Pages':
                u=SITE+dim['landingPage'];rec.update(page_fields(u,pages));rec['selection_reason']=selected.get(u,'selected')
            if suffix=='Channels':rec.update(channel=dim['sessionDefaultChannelGroup'],channel_scope='Session default channel group')
            if suffix=='Events':rec['event_name']=dim['eventName']
            if 'keyEvents' in row:rec['key_events_per_user']=row['keyEvents']/row['totalUsers'] if row['totalUsers'] else ''
            rec['id']=digest(['GA4',prop['id'],period,str(rs),str(d),dim,scoped,suffix]);packed.append(rec)
        if suffix=='Landing Pages':
            present={(r['end'],r['page_url']) for r in packed}
            for d in (days(qstart,end) if period=='daily' else [end]):
                for u,reason in selected.items():
                    if (str(d),u) in present:continue
                    rs=d if period=='daily' else start;dim={'landingPage':urlsplit(u).path}
                    packed.append({'id':digest(['GA4',prop['id'],period,str(rs),str(d),dim,scoped,suffix]),'source':'GA4','property':prop['id'],'language':lg,
                        'period':period,'start':str(rs),'end':str(d),'timezone':tz,'quality':ga_quality(meta,d,tz,now,rs),
                        'data_status':'no_data_returned','scope':scoped,'hostname_filter':'hostName EXACT '+HOST,'scope_version':SCOPE_VERSION,
                        'dimensions':json.dumps(dim,sort_keys=True),**page_fields(u,pages),'selection_reason':reason,'collected_at':stamp()})
        tab='Manual Results' if manual else table('GA4',suffix)
        if manual:
            for r in packed:
                r.update(view=suffix, requested_url=exact, first_user_channel=channel_label,
                         report_granularity='daily' if period == 'daily' else 'total')
        def partition(r):
            return str(r.get('property'))==prop['id'] and r.get('period')==period and str(qstart)<=r.get('end','')<=str(end) and r.get('scope')==scoped and (not manual or r.get('view')==suffix)
        save(store,tab,packed,partition,metrics);total+=len(packed)
    if not manual:
        site={r['end']:r for r in store.read('GA4 Site') if str(r.get('property'))==prop['id'] and r.get('period')==period and str(qstart)<=r.get('end','')<=str(end)}
        sums={}
        for r in store.read('GA4 Channels'):
            if str(r.get('property'))==prop['id'] and r.get('period')==period and r['end'] in site:sums[r['end']]=sums.get(r['end'],0)+float(r.get('sessions') or 0)
        store.upsert('GA4 Data Quality',[{'id':digest([prop['id'],period,d,'channel_sum']),'property':prop['id'],'language':lg,'period':period,'start':site[d]['start'],'end':d,
            'api_sessions':site[d].get('sessions'),'channel_rows_sum':value,'status':'matches' if value==site[d].get('sessions') else 'non_additive_review',
            'meaning':'Use API site total; do not sum or rescale channel rows. Cause not established.','checked_at':stamp()} for d,value in sums.items()])
    return {'rows':total,'timezone':tz,'status':ga_quality({},end,tz,now,start)}

def collect_business_events(api,store,prop,start,end,now,period='daily'):
    from .analytics import ga_filter,ga_quality
    if end<LAUNCH:return {'status':'prelaunch','rows':0}
    tz=api.ga_timezone(prop['id']);qstart=max(start,LAUNCH)
    mappings=[r for r in store.read('Event Mapping') if str(r.get('confirmed','')).lower()=='true' and r.get('event_name')=='software_download' and r.get('language','all') in ('all',prop['language'])]
    if not mappings:return {'status':'not_configured','rows':0}
    f=append_filter(ga_filter(),'eventName',['software_download'])
    rows,meta=api.ga(prop['id'],qstart,end,['date'] if period=='daily' else [],['eventCount','totalUsers'],f)
    observed={str(day(r['date'])) if period=='daily' else str(end):r for r in rows}
    totals={r['end']:r for r in store.read('GA4 Site') if str(r.get('property'))==prop['id'] and r.get('period')==period}
    records=[]
    for d in (days(qstart,end) if period=='daily' else [end]):
        r=observed.get(str(d),{});denom=totals.get(str(d),{}).get('totalUsers');rs=d if period=='daily' else start
        records.append({'id':digest([prop['id'],period,str(rs),str(d),'software_download']),'property':prop['id'],'language':prop['language'],
            'period':period,'start':str(rs),'end':str(d),'action':'software_download','event_name':'software_download',
            'event_count':r.get('eventCount',''),'converting_users':r.get('totalUsers',''),'eligible_users':denom,
            'user_conversion_rate':r['totalUsers']/denom if r and denom else '',
            'data_status':'returned' if r else 'waiting_for_event_data','quality':ga_quality(meta,d,tz,now,rs),'timezone':tz,
            'hostname_filter':'hostName EXACT '+HOST,'scope_version':SCOPE_VERSION,'collected_at':stamp()})
    store.upsert('GA4 Business Events',records)
    return {'status':'success' if rows else 'waiting_for_event_data','rows':len(records),'event_name':'software_download'}


def collect_ai_traffic(api,store,prop,start,end,now,period='daily'):
    """Collect AI-referral sessions and write daily/weekly/monthly rows.

    The source breakdown and the aggregate AI segment are queried separately:
    source rows provide explainable domains while the aggregate query provides
    exact active users for the whole AI segment.  AI is a segmentation of the
    GA4 total, so its sessions must never be added to the ordinary channel
    total a second time.
    """
    from .analytics import ga_filter,ga_quality
    from .ai_traffic import AI_SOURCE_TAB,AI_TRAFFIC_TAB,api_filter,source_rows,matches
    if end<LAUNCH:return {'status':'prelaunch','rows':0}
    qstart=max(start,LAUNCH);tz=api.ga_timezone(prop['id']);mappings=source_rows(store.read(AI_SOURCE_TAB))
    if not mappings:return {'status':'not_configured','rows':0}
    dimensions=(['date'] if period=='daily' else [])+['sessionSource','sessionMedium','sessionSourceMedium','sessionDefaultChannelGroup']
    metrics=['sessions','activeUsers','engagedSessions']
    scoped=scope('', '', True)
    breakdown,breakdown_meta=api.ga(prop['id'],qstart,end,dimensions,metrics,ga_filter())
    total_dimensions=['date'] if period=='daily' else []
    ai_totals,totals_meta=api.ga(prop['id'],qstart,end,total_dimensions,metrics,api_filter(ga_filter(),mappings))

    def as_number(value):
        try:
            number=float(value)
            return int(number) if number.is_integer() else number
        except (TypeError,ValueError):
            return 0

    def key_date(row):
        return str(day(row['date'])) if period=='daily' and row.get('date') else str(end)

    grouped={}
    for raw in breakdown:
        mapping=matches(raw,mappings)
        if not mapping:continue
        d=key_date(raw);source=str(raw.get('sessionSource') or '(direct source unavailable)');medium=str(raw.get('sessionMedium') or '(not set)');channel=str(raw.get('sessionDefaultChannelGroup') or '')
        bucket=grouped.setdefault((d,mapping['id'],source,medium,channel),{'mapping':mapping,'sessions':0,'activeUsers':0,'engagedSessions':0})
        for metric in metrics:bucket[metric]+=as_number(raw.get(metric))
    total_by_day={key_date(row):row for row in ai_totals}
    site_totals={str(r.get('end')):r for r in store.read('GA4 Site') if str(r.get('property'))==str(prop['id']) and r.get('period')==period and str(qstart)<=str(r.get('end',''))<=str(end)}
    dates=[str(d) for d in days(qstart,end)] if period=='daily' else [str(end)]
    records=[]
    for d in dates:
        rs=d if period=='daily' else str(start)
        aggregate=total_by_day.get(d,{})
        ai_sessions=as_number(aggregate.get('sessions'))
        ai_active=as_number(aggregate.get('activeUsers'))
        ai_engaged=as_number(aggregate.get('engagedSessions'))
        site=site_totals.get(d,{})
        site_sessions=site.get('sessions','')
        try:share=ai_sessions/float(site_sessions) if site_sessions not in ('',None) and float(site_sessions)>0 else ''
        except (TypeError,ValueError):share=''
        quality=ga_quality(totals_meta or breakdown_meta,date.fromisoformat(d),tz,now,date.fromisoformat(rs))
        base={'source':'GA4','property':prop['id'],'language':prop['language'],'period':period,'start':rs,'end':d,
              'timezone':tz,'quality':quality,'scope':scoped,'hostname_filter':'hostName EXACT '+HOST,'scope_version':SCOPE_VERSION,
              'collection_method':'GA4 sessionSource/sessionMedium','match_dimension':'sessionSource','mapping_version':mappings[0]['mapping_version'],
              'total_sessions':site_sessions,'data_status':'returned' if aggregate else 'returned_no_ai_matches','collected_at':stamp()}
        records.append({**base,'id':digest(['GA4 AI Traffic',prop['id'],period,rs,d,'ALL_AI',scoped]),'row_type':'total','ai_source':'ALL_AI',
                        'session_source':'','session_medium':'','source_channel':'AI referral','sessions':ai_sessions,'activeUsers':ai_active,
                        'engagedSessions':ai_engaged,'share_of_sessions':share,'share_of_ai_sessions':1 if ai_sessions else ''})
        for (row_date,source_id,source,medium,channel),bucket in grouped.items():
            if row_date!=d:continue
            source_sessions=bucket['sessions']
            try:source_share=source_sessions/float(site_sessions) if site_sessions not in ('',None) and float(site_sessions)>0 else ''
            except (TypeError,ValueError):source_share=''
            try:ai_share=source_sessions/ai_sessions if ai_sessions else ''
            except (TypeError,ValueError):ai_share=''
            mapping=bucket['mapping']
            records.append({**base,'id':digest(['GA4 AI Traffic',prop['id'],period,rs,d,source_id,source,medium,scoped]),'row_type':'source',
                            'ai_source':mapping['source_name'],'ai_source_id':mapping['id'],'session_source':source,'session_medium':medium,
                            'source_channel':channel or 'AI referral','sessions':source_sessions,'activeUsers':bucket['activeUsers'],
                            'engagedSessions':bucket['engagedSessions'],'share_of_sessions':source_share,'share_of_ai_sessions':ai_share,
                            'mapping_pattern':mapping['pattern']})
    def partition(row):
        return str(row.get('property'))==str(prop['id']) and row.get('period')==period and str(qstart)<=str(row.get('end',''))<=str(end) and row.get('scope')==scoped
    save(store,AI_TRAFFIC_TAB,records,partition,('sessions','activeUsers','engagedSessions','share_of_sessions','share_of_ai_sessions'))
    return {'status':ga_quality(totals_meta or breakdown_meta,end,tz,now,start),'rows':len(records),'sources':len({k[1] for k in grouped}),
            'mapping_version':mappings[0]['mapping_version'],'requests':2}

def collect_gsc(api,store,start,end,period='daily',lang='all',exact='',prefix='',manual=False,views=None):
    if end<LAUNCH:return {'rows':0,'status':'prelaunch'}
    qstart=max(start,LAUNCH);requested_end=end
    # Probe beyond launch to recover Google's actual publication boundary, even before any launch-day final rows exist.
    _,meta,_=api.gsc(qstart-timedelta(days=7),end,['date'],'all','all')
    finals,_,_=api.gsc(qstart-timedelta(days=7),end,['date'],'all','final')
    incomplete=meta.get('firstIncompleteDate') or meta.get('first_incomplete_date')
    through=max((r['date'] for r in finals),default='')
    if incomplete:through=str(min(end,day(incomplete)-timedelta(days=1)))
    if period=='daily':
        if not through or day(through)<qstart:
            return {'rows':0,'status':'waiting_for_final_data','final_through':through,
                    'first_incomplete_date':incomplete or '', 'requested_end':str(requested_end),
                    'detail':'No finalized launch-day data in the requested window; preview rows are not collected.'}
        end=min(end,day(through))
    pages=registry(store)
    state='final';scoped=scope(exact,prefix);total=0;query_cache={}
    for lg in (LANGS+('all',) if lang=='all' else (lang,)):
        for suffix,dimensions in [('Daily',[]),('Pages',['page']),('Queries',['query'])]:
            if views is not None and suffix not in views:continue
            if lg=='all' and dimensions:continue
            dims=(['date'] if period=='daily' else [])+dimensions;selected={};capped=False;rows=[];info={}
            if suffix=='Pages':
                def top(rs,re):
                    if re<LAUNCH:return []
                    ranked,_,_=api.gsc(max(LAUNCH,rs),re,['page'],lg,state,limit=TOP_PAGES)
                    return [r['page'] for r in ranked]
                if exact:
                    selected={pure_url(exact):'manual_query'}
                else:
                    ps,pe=previous_range(start,end,period)
                    selected=selected_pages(top(qstart,end),pages,lg,top(ps,pe) if period!='daily' else ())
                if prefix:selected={u:v for u,v in selected.items() if urlsplit(u).path.startswith(prefix)}
                for u in selected:
                    batch,info,cap=api.gsc(qstart,end,dims,lg,state,u);rows+=batch;capped|=cap
            elif suffix=='Queries':
                from .query_selection import collect_queries
                if period=='daily':
                    for d in days(qstart,end):
                        batch,info=collect_queries(api,d,d,period,lg,exact,prefix,query_cache)
                        rows.extend({**r,'date':str(d)} for r in batch)
                else:
                    rows,info=collect_queries(api,qstart,end,period,lg,exact,prefix,query_cache)
            else:
                rows,info,capped=api.gsc(qstart,end,dims,lg,state,exact,prefix,limit=TOP_QUERIES if suffix=='Queries' else None)
            packed=[]
            def quality(d):
                if not through or str(d)>through:return 'provisional'
                if capped:return 'limited'
                if start<LAUNCH and period!='daily':return 'partial_launch'
                return 'final' if through and str(d)<=through else 'provisional'
            for raw in rows:
                row=dict(raw);d=row.pop('date') if period=='daily' else str(end);rs=d if period=='daily' else str(start)
                dim={k:row.pop(k) for k in dimensions}
                rec={'source':'GSC','language':lg,'period':period,'start':rs,'end':d,'timezone':'America/Los_Angeles','quality':quality(d),
                     'data_status':'returned','dimensions':json.dumps(dim,sort_keys=True),**row,'collected_at':stamp(),'scope':scoped,
                     'aggregation':info.get('responseAggregationType','unknown'),'coverage':'selected_rows_not_exhaustive' if dimensions else 'api_aggregate',
                     'final_through':through,'first_incomplete_date':incomplete or '', 'data_state':'final'}
                if suffix=='Pages':rec.update(page_fields(dim['page'],pages));rec.update(original_url=dim['page'],selection_reason=selected.get(pure_url(dim['page']),'selected'))
                if suffix=='Queries':rec.update(query=dim['query'],coverage='candidate_pool_union_not_exhaustive')
                rec['id']=digest(['GSC',lg,period,rs,d,rec['dimensions'],scoped,suffix]);packed.append(rec)
            if suffix=='Pages':
                present={(r['end'],r['page_url']) for r in packed}
                for d in (days(qstart,end) if period=='daily' else [end]):
                    for u,reason in selected.items():
                        if (str(d),u) in present:continue
                        rs=str(d) if period=='daily' else str(start);dim=json.dumps({'page':u},sort_keys=True)
                        packed.append({'id':digest(['GSC',lg,period,rs,str(d),dim,scoped,suffix]),'source':'GSC','language':lg,'period':period,
                            'start':rs,'end':str(d),'timezone':'America/Los_Angeles','quality':quality(d),'data_status':'no_data_returned',
                            'dimensions':dim,**page_fields(u,pages),'original_url':u,'selection_reason':reason,'scope':scoped,
                            'final_through':through,'first_incomplete_date':incomplete or '','collected_at':stamp(),'aggregation':'byPage','data_state':'final'})
            tab='Manual Results' if manual else table('GSC',suffix)
            if manual:
                for r in packed:
                    r.update(view=suffix, requested_url=exact,
                             report_granularity='daily' if period == 'daily' else 'total')
            old={r.get('id'):r for r in store.read(tab)}
            for i,r in enumerate(packed):
                if old.get(r['id'],{}).get('quality')=='final' and r['quality']=='provisional':packed[i]=old[r['id']]
            def partition(r):
                return (not capped and r.get('source')=='GSC' and r.get('language')==lg and r.get('period')==period
                    and str(qstart)<=r.get('end','')<=str(end) and r.get('scope')==scoped
                    and (r.get('quality')!='final' or bool(through) and r.get('end','')<=through) and (not manual or r.get('view')==suffix))
            save(store,tab,packed,partition,('clicks','impressions','ctr','position'));total+=len(packed)
    return {'rows':total,'final_through':through,'first_incomplete_date':incomplete or '',
            'requested_end':str(requested_end),'collected_start':str(qstart),'collected_end':str(end),'data_state':'final',
            'status':'partial_launch' if start<LAUNCH and through>=str(end) else 'final' if through>=str(end) else 'pending'}
