import {useEffect, useState} from 'react';
import './message-fleet.css';

type Room = {room_id:string;label:string;appearances:number;status:string;last_packet:number|null;
  packets:number;danmaku:number;gift_packets:number};
type Fleet = {enabled:false} | {enabled:true;online:boolean;paused:boolean;storage_full:boolean;rooms:Room[]};
const labels: Record<string,string> = {connected:'采集中', waiting:'守候中', checking:'查播中',
  connecting:'连接中', queued:'排队中', disconnected:'断线待重连', refused:'暂缓重连', alias:'短号待核对'};

export function MessageFleet(){
  const [data,setData]=useState<Fleet>();
  const [unavailable,setUnavailable]=useState(false);
  const [filter,setFilter]=useState('');
  const [onlyLive,setOnlyLive]=useState(false);
  const [page,setPage]=useState(0);
  useEffect(()=>{
    const controller=new AbortController();
    let timer:number;
    async function refresh(){
      try{
        const res=await fetch(import.meta.env.BASE_URL+'api/dashboard/message-fleet',{signal:controller.signal});
        if(!res.ok)throw new Error('unavailable');
        const next: Fleet=await res.json();
        if(!controller.signal.aborted){setData(next);setUnavailable(false);}
      }catch{if(!controller.signal.aborted)setUnavailable(true);}
      finally{if(!controller.signal.aborted)timer=window.setTimeout(refresh,15000);}
    }
    void refresh();
    return()=>{controller.abort();window.clearTimeout(timer);};
  },[]);
  if(data?.enabled===false || (!data && !unavailable))return null;
  const rooms=data?.enabled ? data.rooms : [];
  const live=!!(data?.enabled && data.online && !unavailable);
  const matching=rooms.filter(r=>(!onlyLive || (live && r.status==='connected')) &&
    (r.room_id.includes(filter.trim()) || r.label.toLowerCase().includes(filter.trim().toLowerCase())));
  const pages=Math.max(1,Math.ceil(matching.length/24));
  const current=Math.min(page,pages-1);
  return <section className="fleet-panel" aria-label="热门榜纯消息监控">
    <header><div><h2>热门榜 · 纯消息监控</h2><p>{rooms.length} 房 · {!live ? '采集状态暂不可用' : data?.enabled && data.storage_full ? '存储已满，暂停记录' : `${rooms.filter(r=>r.status==='connected').length} 房已连接`} · 仅互动消息</p>
      {live && data?.enabled && data.paused && <small>平台暂时拒绝请求，已暂停新连接</small>}</div>
      <div className="fleet-filters"><input aria-label="搜索房间" placeholder="搜索主播或房号" value={filter} onChange={e=>{setFilter(e.target.value);setPage(0);}}/>
        <label><input type="checkbox" checked={onlyLive} onChange={e=>{setOnlyLive(e.target.checked);setPage(0);}}/>仅采集中</label></div></header>
    <div className="fleet-grid">{matching.slice(current*24,current*24+24).map(r=><article key={r.room_id} className="fleet-card">
      <div><a href={`https://live.bilibili.com/${r.room_id}`} target="_blank" rel="noreferrer" title={r.label}>{r.label}</a>
        <span className={live && r.status==='connected'?'fleet-active':''}>{live ? (labels[r.status] ?? '状态待确认') : '未连接'}</span></div>
      <small>房号 {r.room_id} · 上榜 {r.appearances} 次</small>
      <p>弹幕 {r.danmaku.toLocaleString()} · 付费相关包 {r.gift_packets.toLocaleString()}</p>
      <small>最近消息 {r.last_packet ? new Date(r.last_packet*1000).toLocaleString() : '—'}</small>
    </article>)}</div>
    {matching.length===0 && <p>暂无符合条件的房间</p>}
    {pages>1 && <nav aria-label="纯消息房间分页"><button disabled={current===0} onClick={()=>setPage(current-1)}>上一页</button>
      <span>{current+1} / {pages} 页 · {matching.length} 房</span><button disabled={current===pages-1} onClick={()=>setPage(current+1)}>下一页</button></nav>}
  </section>;
}
