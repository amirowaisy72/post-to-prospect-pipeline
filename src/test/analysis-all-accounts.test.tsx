import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

const ACCOUNTS = [
  { id: "acc-1", name: "BT1", facebookName: "Jerrell Corkery" },
  { id: "acc-2", name: "BT2", facebookName: "BT2" },
  { id: "acc-3", name: "BT3", facebookName: "Ananya Sharma" },
].map((a) => ({
  ...a,
  status: "active" as const,
  createdAt: "2026-12-07T00:00:00.000Z",
  facebookCreatedAt: null,
}));

function seedState(over: Partial<AppState> = {}): AppState {
  return {
    ...createSeedState(),
    accounts: ACCOUNTS,
    sources: [],
    posts: [],
    leads: [],
    activity: [],
    threads: [],
    chatMessages: [],
    settings: createDefaultSettings(),
    activeAccountId: "acc-3",
    defaultAccountId: "acc-1",
    workingAsAll: true,
    ...over,
  };
}

async function renderAt(path: string) {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

// Exact reported state: 71/221 checked, 3 matches found, target 15;
// BT1 34/135 0 matches, BT2 8/8 1 match, BT3 29/78 2 matches.

const source=(id:string,name:string)=>({id,name,type:"group",url:`https://facebook.com/groups/${id}`,status:"joined",postCount:3,peopleCount:5,memberCount:100});
const SOURCES:Record<string,unknown[]>={"acc-1":[source("s1","BT1 Stock Group")],"acc-2":[source("s2","BT2 Stock Group")],"acc-3":[source("s3","BT3 Stock Group")]};
const run=(id:string,accountId:string,matches:number)=>({id,accountId,status:"done",createdAt:"2026-12-10T10:00:00.000Z",finishedAt:null,criteria:`Query ${accountId}`,quantity:5,provider:"ollama",model:"m",sourceIds:[`s${accountId.slice(-1)}`],progress:{people:5,judged:5,matches},error:null,matchCount:matches,live:false});
const RUNS:Record<string,unknown[]>={"acc-1":[run("run-bt1","acc-1",0)],"acc-2":[run("run-bt2","acc-2",1)],"acc-3":[run("run-bt3","acc-3",2)]};
function fetchMock(){return vi.fn(async(url:string,init?:RequestInit)=>{const path=String(url);
 if(path.includes("/health"))return json({chat:{watching:true,threads:0}});
 if(path.endsWith("/jobs"))return json({jobs:[]});
 if(path.includes("/sources?")){const id=new URL(path,"http://agent").searchParams.get("accountId")??"";return json({sources:SOURCES[id]??[]});}
 if(path.includes("/chat/threads"))return json({watching:true,threads:[]});
 if(path.includes("/chat/limits"))return json({paused:false,until:null,reason:"",queued:0,newChatsToday:0,commentsToday:0});
 if(path.endsWith("/agent/agents"))return json({multiAgent:true,backend:"bitbrowser",agents:ACCOUNTS.map((a,i)=>({accountId:a.id,facebookName:a.facebookName,profileId:`p${i}`,port:8001+i,role:i?"sidecar":"hub",status:"running",activity:{state:"idle",detail:"",watching:true},browser:"alive",sendsToday:0,lastError:null,startedAt:"2026-12-10T09:00:00.000Z",logFile:"",stableMode:null}))});
 if(path.includes("/analysis/unchecked"))return json({sources:{}});
 if(path.includes("/analysis/runs?")){const id=new URL(path,"http://agent").searchParams.get("accountId")??"";return json({runs:RUNS[id]??[]});}
 if(path.endsWith("/analysis/runs/run-bt3")){const raw="Edit cover photo Share a thought... Ananya Sharma 13 friends People You May Know Followed by 32K";const reason="Member scan match: Hobbies include Reading, Traveling, and Stock Market";const rawBullish="Bullish Eyes 542 followers · 49 following WhatsApp Your journey to financial freedom starts here Personal details";const reasonBullish="Member scan match: Interested in financial growth and markets";return json({run:{...(RUNS["acc-3"]![0] as object),matches:[{personKey:"ananya",name:"Ananya Sharma",profileUrl:"https://facebook.com/ananya",score:85,bonus:0,combined:85,role:"member",reason,quote:raw,where:"post",postId:"p1",postUrl:"",postTitle:"",category:"other",reference:{authorName:"Ananya Sharma",itemText:raw,itemKind:"post",postText:raw},lastActiveAt:null,activityCount:1},{personKey:"bullish",name:"Bullish Eyes",profileUrl:"https://facebook.com/bullish",score:85,bonus:0,combined:85,role:"member",reason:reasonBullish,quote:rawBullish,where:"post",postId:"p2",postUrl:"",postTitle:"",category:"other",reference:{authorName:"Bullish Eyes",itemText:rawBullish,itemKind:"post",postText:rawBullish},lastActiveAt:null,activityCount:1}],rejected:[]}});}
 if(path.includes("/analysis/feedback"))return json({labels:{}});
 return json({},404);});}
describe("AI Analysis page scope",()=>{
 afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();});
 beforeEach(()=>{window.localStorage.clear();vi.stubGlobal("fetch",fetchMock());});
 it("Working as all shows all data and analyses in one combined list without account section headings",async()=>{
  window.localStorage.setItem(STORAGE_KEY,JSON.stringify(seedState({activeAccountId:"acc-3",workingAsAll:true})));
  await renderAt("/analysis");
  expect(await screen.findByText("BT1 Stock Group")).toBeInTheDocument();
  expect(screen.getByText("BT2 Stock Group")).toBeInTheDocument();
  expect(screen.getByText("BT3 Stock Group")).toBeInTheDocument();
  expect(screen.queryByText(/BT1 · Jerrell Corkery/)).not.toBeInTheDocument();
  expect(screen.queryByText(/BT2 · BT2/)).not.toBeInTheDocument();
  expect(screen.queryByText(/BT3 · Ananya Sharma/)).not.toBeInTheDocument();
  expect(screen.getByText("Query acc-1")).toBeInTheDocument();
  expect(screen.getByText("Query acc-2")).toBeInTheDocument();
  expect(screen.getByText("Query acc-3")).toBeInTheDocument();
  expect(screen.getByText(/1 matches/)).toBeInTheDocument();
  expect(screen.getByText(/2 matches/)).toBeInTheDocument();
  const links=screen.getAllByRole("link").map(a=>a.getAttribute("href")??"");
  expect(links.some(h=>h.includes("/analysis/run-bt1")&&h.includes("account=acc-1"))).toBe(true);
  expect(links.some(h=>h.includes("/analysis/run-bt2")&&h.includes("account=acc-2"))).toBe(true);
  expect(links.some(h=>h.includes("/analysis/run-bt3")&&h.includes("account=acc-3"))).toBe(true);
 });
 it("saved member match shows clean reason, not raw profile scrape text",async()=>{
  window.localStorage.setItem(STORAGE_KEY,JSON.stringify(seedState()));
  await renderAt("/analysis/run-bt3?account=acc-3");
  expect((await screen.findAllByText(/Hobbies include Reading, Traveling, and Stock Market/)).length).toBeGreaterThanOrEqual(1);
  expect(screen.queryByText(/Edit cover photo/)).not.toBeInTheDocument();
  expect(screen.queryByText(/People You May Know/)).not.toBeInTheDocument();
  expect(screen.queryByText(/542 followers/)).not.toBeInTheDocument();
  expect((await screen.findAllByText(/Interested in financial growth and markets/)).length).toBeGreaterThanOrEqual(1);
 });
 it("BT3 Add to Leads works for Ananya and Bullish even if Ananya is a lead under another account, badge and count sync",async()=>{
  const existing={id:"lead-old",name:"Ananya Sharma",profileUrl:"https://facebook.com/ananya",priority:"other",reason:"old",quotedComment:"",sourcePostId:"x",accountId:"acc-1",status:"new"} as Lead;
  window.localStorage.setItem(STORAGE_KEY,JSON.stringify(seedState({leads:[existing]})));
  await renderAt("/analysis/run-bt3?account=acc-3");
  expect(await screen.findByText("Bullish Eyes")).toBeInTheDocument();
  expect(screen.getByText(/0 in Leads/)).toBeInTheDocument();
  const addButtons=screen.getAllByRole("button",{name:/Add to Leads/});
  expect(addButtons).toHaveLength(2);
  fireEvent.click(addButtons[0]!);
  await waitFor(()=>expect(screen.getByText(/1 in Leads/)).toBeInTheDocument());
  fireEvent.click(screen.getByRole("button",{name:/Add to Leads/}));
  await waitFor(()=>expect(screen.getByText(/2 in Leads/)).toBeInTheDocument());
  expect(screen.getAllByText("In Leads")).toHaveLength(2);
  const saved=JSON.parse(window.localStorage.getItem(STORAGE_KEY)??"{}") as AppState;
  expect(saved.leads.filter(l=>l.accountId==="acc-3").map(l=>l.name).sort()).toEqual(["Ananya Sharma","Bullish Eyes"]);
 });
 it("matches are all selected by default, can uncheck, Add selected to Leads bulk once",async()=>{
  window.localStorage.setItem(STORAGE_KEY,JSON.stringify(seedState()));
  await renderAt("/analysis/run-bt3?account=acc-3");
  expect(await screen.findByText("Bullish Eyes")).toBeInTheDocument();
  const boxes=screen.getAllByRole("checkbox",{name:/Select .* for Leads/});
  expect(boxes).toHaveLength(2);
  expect(boxes.every(b=>(b as HTMLInputElement).checked||b.getAttribute("aria-checked")==="true")).toBe(true);
  fireEvent.click(boxes[0]!);
  fireEvent.click(screen.getByRole("button",{name:/Add selected to Leads/}));
  await waitFor(()=>expect(screen.getByText(/1 in Leads/)).toBeInTheDocument());
  expect(screen.getAllByText("In Leads")).toHaveLength(1);
  expect(screen.getAllByRole("button",{name:/Add to Leads/})).toHaveLength(1);
  const saved=JSON.parse(window.localStorage.getItem(STORAGE_KEY)??"{}") as AppState;
  expect(saved.leads.filter(l=>l.accountId==="acc-3").map(l=>l.name)).toEqual(["Bullish Eyes"]);
 });
 it("individual account shows only that account",async()=>{
  window.localStorage.setItem(STORAGE_KEY,JSON.stringify(seedState({activeAccountId:"acc-3",workingAsAll:false})));
  await renderAt("/analysis");
  expect(await screen.findByText("BT3 Stock Group")).toBeInTheDocument();
  expect(screen.queryByText("BT1 Stock Group")).not.toBeInTheDocument();
  expect(screen.queryByText("Query acc-2")).not.toBeInTheDocument();
  expect(screen.getByText("Query acc-3")).toBeInTheDocument();
 });
});
