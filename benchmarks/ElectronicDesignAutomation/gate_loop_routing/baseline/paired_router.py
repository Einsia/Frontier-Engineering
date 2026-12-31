"""Place drivers and route the two members of each gate loop together."""
import json
from pathlib import Path

# EVOLVE-BLOCK-START
import math
import os
import random
import time
from collections import namedtuple
from heapq import heappush, heappop

START_WALL = time.monotonic()
for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[variable] = "1"

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

# A score unit is 1/1800 of link loss. A single planar step costs 4 on
# each lane, two simultaneous vias cost 225, one tile of gap costs 150.
W = 65
F = W * W
N = 2 * F
SKIP = 2 * N
INF = 10**7
EPS = 1e-6
ZERO = [0.] * (2 * N + 1)

def adjacent(i):
    if i % W: yield i - 1, 8
    if i % W < W - 1: yield i + 1, 8
    if i // W % W: yield i - W, 8
    if i // W % W < W - 1: yield i + W, 8
    yield (i + F if i < F else i - F), 225

NB = [list(adjacent(i)) for i in range(N)]
XY = [(i % W, i // W % W) for i in range(N)]
NEAR = [{i} | {j for j,d in NB[i] if d == 8} for i in range(N)]
REV = [row[::-1] for row in NB]

def span(a,b):
    return math.dist(XY[a], XY[b]) * 12

def trace_cost(a):
    return 4 * (len(a) - 1) + 108.5 * sum(abs(i-j) == F for i,j in zip(a,a[1:]))

def paired_cells(a,b):
    # Encode the channels separately so only same-lane visits conflict.
    return a + [i + N for i in b]

def erase_loops(a):
    if len(a) == len(set(a)): return a
    seen, path = set(), []
    for i in a:
        if i in seen:
            while path[-1] != i: seen.remove(path.pop())
        else:
            seen.add(i)
            path.append(i)
    return path

def within_one(a,b):
    as_, bs = set(a), set(b)
    return all(not NEAR[i].isdisjoint(bs) for i in as_-bs) and all(
        not NEAR[i].isdisjoint(as_) for i in bs-as_)

Route = namedtuple("Route","cost sig ret cells")
Layout = namedtuple("Layout","top total site paths cells")

def route(cost, s, r):
    return Route(cost, s, r, paired_cells(s,r))

def layout(site, foot, paths):
    return Layout(max(x.cost for x in paths), sum(x.cost for x in paths),
                  site, tuple(paths), foot.union(*(x.cells for x in paths)))

def objective(combo):
    # Multiplying the weighted maximum and mean by 60 gives 36:1.
    return 36 * max(x.top for x in combo) + sum(x.total for x in combo)

def to_json(combo):
    return {"sites":[x.site for x in combo],
            "signal":[p.sig for x in combo for p in x.paths],
            "return":[p.ret for x in combo for p in x.paths]}

# Paired search states consist of coincident tiles or two adjacent tiles.
# Edges move one lane, move both in parallel, or change face together.
SHIFT = [0, -1, 1, -W, W]
CODE = {d:i*N for i,d in enumerate(SHIFT)}
def pair_edges():
    for s in range(N):
        for r,k in NB[s]:
            yield s,r,k
            if k == 225: continue
            d = r - s
            q = s + CODE[d]
            yield s,q,4
            yield q,s,4
            yield r,q,4
            yield q,r,4
            for t,x in NB[s]:
                if x == 225 or abs(t-s) != abs(d):
                    yield q,t+CODE[d],x

PA = [i%N for i in range(5*N)]
PB = [i%N + SHIFT[i//N] for i in range(5*N)]
EU, EV, EW = np.array(list(pair_edges()), dtype=np.int32).T
UA, UB = np.array(PA, dtype=np.int32), np.clip(np.array(PB, dtype=np.int32),0,N-1)

def distances(g, goals):
    d = dijkstra(g, indices=list(goals), min_only=True, limit=1600)
    return np.minimum(d,INF).astype(np.int32).tolist()

class Grid:
    def __init__(self, b):
        self.sinks = {l["sink"] for l in b["links"]}
        self.sources = {l["source"] for l in b["links"]}
        fixed = set(b["locked"]) - self.sinks
        s = fixed | set(b["signal_block"])
        r = fixed | set(b["return_block"])
        self.hard = set(paired_cells(list(s),list(r)))
        self.block = bytearray(2*N + 1)
        for i in self.hard | self.sinks | {j+N for j in self.sources}: self.block[i] = 1
        # Precompute reverse shortest path lower bounds in the static graphs.
        # On shared prefixes we can exclude all terminal pads from transit.
        u,v,w = [],[],[]
        common = s | r
        closed = common | self.sinks | self.sources
        for i in range(N):
            if i in common: continue
            for j,c in NB[i]:
                if j not in closed:
                    u.append(i); v.append(j); w.append(c)
        self.common = csr_matrix((w,(u,v)),shape=(N,N))
        ok_s, ok_r = np.ones(N,bool), np.ones(N,bool)
        ok_s[list(s)] = False
        ok_r[list(r)] = False
        ok = ok_s[UA] & ok_r[UB]
        legal = ok[EU] & ok[EV]
        u,v,w = EU[legal],EV[legal],EW[legal]
        self.graph = csr_matrix((w,(u,v)),shape=(5*N,5*N))
        self.adj = [[] for i in range(5*N)]
        for x,y,c in zip(u.tolist(),v.tolist(),w.tolist()):
            a = PA[y] if PA[y] != PA[x] else SKIP
            d = PB[y]+N if PB[y] != PB[x] else SKIP
            self.adj[x].append((y,a,d,c))
        self.nets = [Net(self,l) for l in b["links"]]

class Ending:
    def __init__(self,grid,options,charge):
        self.suffix = options
        self.penalty = charge
        self.h = distances(grid.common, options)
        a,b = next(iter(options.values()))
        self.shape = set(a+b)
        self.hide = self.shape - options.keys()
        self.shared = set(a).intersection(b)
        self.require = ()

class Net:
    def __init__(self,grid,l):
        self.adj = grid.adj
        t,u = self.t,self.u = l["sink"],l["source"]
        self.ends = []
        self.h = None
        self.split = False
        if u in NEAR[t] and t != u:
            # Adjacent endpoints have opposite checkerboard colors, so
            # two simple paths with the same start cannot have gap zero.
            self.ends.append(Ending(grid,{t:([t],[t,u]),u:([u,t],[u])},154))
            self.goal = t + CODE[u-t]
            self.charge = 150
        elif math.dist(XY[t],XY[u]) == 2 and t//F == u//F:
            m = (t+u)//2
            step = 1 if abs(t-u) == 2*W else W
            # Visit an identical set of six cells in different orders,
            # allowing both lanes to end at their own pad with zero gap.
            for d in (-step,step):
                p,q,r = t+d,m+d,u+d
                if p not in NEAR[t] or r not in NEAR[u]: continue
                if any(grid.block[x] or grid.block[x+N] for x in (p,q,r,m)): continue
                self.ends.append(Ending(grid,{
                    p:([p,q,r,u,m,t],[p,t,m,q,r,u]),
                    r:([r,u,m,q,p,t],[r,q,p,t,m,u]),
                    m:([m,u,r,q,p,t],[m,t,p,q,r,u])},40))
            if grid.block[m] or grid.block[m+N]:
                self.other_endings(grid)
                return
            self.ends.append(Ending(grid,{m:([m,t],[m,u])},158))
            self.goal,self.split,self.charge = m,True,158
        else:
            self.other_endings(grid)
            return
        self.h = distances(grid.graph,[self.goal])

    def other_endings(self,grid):
        # A shared approach can also split at a local junction when a
        # different breakout pattern does not fit a small aligned pair.
        t,u = self.t,self.u
        if t==u:
            self.ends.append(Ending(grid,{t:([t],[u])},0))
            return
        dx,dy = XY[u][0]-XY[t][0], XY[u][1]-XY[t][1]
        if t//F==u//F and abs(dx)==abs(dy)==1:
            p,q = t+dx,t+dy*W
            if all(not grid.block[x] and not grid.block[x+N] for x in (p,q)):
                self.ends.append(Ending(grid,{
                    p:([p,u,q,t],[p,t,q,u]),
                    q:([q,u,p,t],[q,t,p,u])},24))
        # Search backwards from the two endpoints on their own lanes.
        # Only a few nearby, well-aligned branches are needed.
        branches = []
        for target,shift in ((t,0),(u,N)):
            paths = {target:[target]}
            q = [(0,target)]
            seen = {target:0}
            while q and len(paths)<240:
                cost,v = heappop(q)
                if seen[v]!=cost: continue
                for j,c in NB[v]:
                    if grid.block[j+shift] or cost+c>=seen.get(j,INF): continue
                    seen[j] = cost+c
                    paths[j] = [j]+paths[v]
                    heappush(q,(cost+c,j))
            branches.append(paths)
        a,b = branches
        choices = []
        for v in a.keys()&b.keys():
            s,r = a[v],b[v]
            if len(s)>1 and len(r)>1 and s[1]==r[1]: continue
            penalty = trace_cost(s)+trace_cost(r)+150*exact_gap(s,r)
            choices.append((penalty,v))
        for charge,v in sorted(choices)[:6]:
            end = Ending(grid,{v:(a[v],b[v])},charge)
            end.require = paired_cells(a[v][1:],b[v][1:])
            self.ends.append(end)

    def shared_route(self,p,b,w,cap,reverse):
        best = None
        cutoff = INF
        for g in sorted(self.ends,key=lambda g:g.h[p]+g.penalty):
            add = g.penalty
            limit = cap-add+EPS
            if g.h[p] > min(limit,cutoff-add): continue
            if any((b[t] or b[t+N]) and t!=p for t in g.shared): continue
            if p in g.shape and p not in g.suffix: continue
            if g.require and any(b[t] for t in g.require): continue
            hide = [t for t in g.hide if not b[t]]
            for t in hide: b[t] = 1
            result = self.shared_astar(p,b,w,g.h,limit,cutoff-add,REV if reverse else NB)
            for t in hide: b[t] = 0
            if result is None: continue
            path,raw = result
            a,r = g.suffix[path[-1]]
            s = path[:-1]
            candidate = route(raw+add,s+a,s+r)
            if g.require:
                value = trace_cost(candidate.sig)+trace_cost(candidate.ret)+150*exact_gap(candidate.sig,candidate.ret)
                candidate = candidate._replace(cost=value)
            val = candidate.cost + sum(w[i] for i in candidate.cells)
            if val < cutoff:
                best,cutoff = candidate,val
        return best

    @staticmethod
    def shared_astar(p,b,w,h,limit,cutoff,order):
        q = [(h[p],0.,0,p,0)]
        parent,seen = {p:-1},{p:0.}
        k = 0
        while q:
            _,neg,_,v,raw = heappop(q)
            if seen[v] != -neg: continue
            if not h[v]:
                path = []
                while v != -1:
                    path.append(v)
                    v = parent[v]
                path.reverse()
                return path,raw
            for i,c in order[v]:
                if b[i] or b[i+N]: continue
                val = raw+c
                if val+h[i] > limit: continue
                d = c-neg+w[i]+w[i+N]
                if d >= seen.get(i,INF): continue
                f = d+h[i]
                if f > cutoff: continue
                k += 1
                heappush(q,(f,-d,k,i,val))
                parent[i] = v
                seen[i] = d
        return None

    def pair_route(self,p,b,w,cap,reverse,cutoff):
        h = self.h
        if h is None: return None
        limit = cap-self.charge+EPS
        cutoff -= self.charge
        if h[p] > min(limit,cutoff): return None
        goal,adj = self.goal,self.adj
        q = [(h[p],0.,0,p,0)]
        parent,seen = {p:-1},{p:0.}
        k = 0
        while q:
            _,neg,_,v,raw = heappop(q)
            if seen[v] != -neg: continue
            if v==goal:
                states = []
                while v!=-1:
                    states.append(v)
                    v = parent[v]
                s = erase_loops([PA[x] for x in reversed(states)])
                r = erase_loops([PB[x] for x in reversed(states)])
                if self.split:
                    s.append(self.t)
                    r.append(self.u)
                if not within_one(s,r): return None
                return route(150+trace_cost(s)+trace_cost(r),s,r)
            for i,a,r,c in (reversed(adj[v]) if reverse else adj[v]):
                if b[a] or b[r]: continue
                val = raw+c
                if val+h[i] > limit: continue
                d = c-neg+w[a]+w[r]
                if d >= seen.get(i,INF): continue
                f = d+h[i]
                if f > cutoff: continue
                k += 1
                heappush(q,(f,-d,k,i,val))
                parent[i] = v
                seen[i] = d
        return None

    def find(self,p,b,w,cap,reverse,mode):
        # Mode 0 uses shared prefixes, mode 1 also tries the full paired
        # graph, and mode 2 goes directly to paired search on adjacent pads.
        off = span(p,self.t)
        cap -= off
        b[self.t] = b[self.u+N] = 0
        best = None
        if mode!=2 or self.split or self.h is None:
            best = self.shared_route(p,b,w,cap,reverse)
        cutoff = INF if best is None else best.cost+sum(w[i] for i in best.cells)-EPS
        if self.split: b[self.t] = b[self.u+N] = 1
        if mode:
            alt = self.pair_route(p,b,w,cap,reverse,cutoff)
            if alt and alt.cost+sum(w[i] for i in alt.cells)<cutoff+EPS: best = alt
        b[self.t] = b[self.u+N] = 1
        if best is not None: return best._replace(cost=best.cost+off)

class Placement:
    def __init__(self,grid,site,idx,s):
        self.site,self.idx = site,idx
        self.nets = grid.nets[idx*6:idx*6+6]
        self.pins = s["pins"]
        self.foot = set(s["body"]+s["pins"])
        self.foot.update([t+N for t in self.foot])
        self.block = grid.block.copy()
        for i in self.foot: self.block[i] = 1
        self.fast,self.starts = [],[]
        self.lb = (INF,INF)
        for k,p in enumerate(self.pins):
            r = self.find(k,self.block,ZERO,1400,False,0)
            full = self.find(k,self.block,ZERO,(r.cost-EPS*2 if r else 1400),False,2)
            if full is None and r is None: return
            self.starts.append(full if full else r)
            self.fast.append(r if r else full)
        self.lb = max(r.cost for r in self.starts),sum(r.cost for r in self.starts)
        self.pool = [{} for k in range(6)]
        self.answers = {}
        for k in range(6):
            self.add(k,self.starts[k])
            self.add(k,self.fast[k])

    def find(self,k,b,w,cap,rev=False,mode=1):
        return self.nets[k].find(self.pins[k],b,w,cap,rev,mode)

    def add(self,k,r):
        key = tuple(r.cells)
        self.pool[k][key] = r
        return r

    def save(self,paths):
        a = layout(self.site,self.foot,paths)
        key = (frozenset(a.cells),a.top)
        if a.total < getattr(self.answers.get(key),'total',INF):
            self.answers[key] = a
        return a

    def greedy(self,order,cap,mode=0,rev=False):
        block = self.block.copy()
        paths = [None]*6
        for k in order:
            r = self.fast[k] if not mode else self.starts[k]
            if r.cost > cap + EPS or any(block[x] and x not in self.foot for x in r.cells if x not in (self.nets[k].t,self.nets[k].u+N)):
                r = self.find(k,block,ZERO,cap,rev,mode)
                if r is None: return
                self.add(k,r)
            paths[k] = r
            for t in r.cells: block[t] = 1
        return self.save(paths)

    def improve(self,answer,rng,stage=2):
        paths = list(answer.paths)
        for _ in range(stage):
            changed = False
            for k in rng.sample(range(6),6):
                old = paths[k]
                if old.cost <= self.starts[k].cost+EPS: continue
                b = self.block.copy()
                for j,r in enumerate(paths):
                    if j!=k:
                        for t in r.cells: b[t] = 1
                a = self.find(k,b,ZERO,old.cost-2*EPS,rng.random()<.5)
                if a:
                    paths[k] = self.add(k,a)
                    changed = True
            if not changed: break
        return self.save(paths)

    def rear_paths(self,cap):
        """Try a path around the back when two pin orders are reversed."""
        first,last = self.pins[0],self.pins[-1]
        dx = XY[last][0]-XY[first][0]
        dy = XY[last][1]-XY[first][1]
        if bool(dx)==bool(dy): return []
        axis = 0 if dx else 1
        normal = 1-axis
        field = lambda p: XY[p][axis]
        y = XY[first][normal]
        if any(XY[p][normal]!=y for p in self.pins): return []
        edge = sum(XY[t][normal]-y for t in self.foot if t<N)
        forward = -1 if edge>0 else 1
        step = W if normal else 1
        lo,hi = sorted((field(first),field(last)))
        same = [k for k,n in enumerate(self.nets) if n.t//F==self.pins[k]//F]
        options = []
        for k in same:
            a,b = field(self.pins[k]),field(self.nets[k].t)
            if not any((a-field(self.pins[j]))*(b-field(self.nets[j].t))<0 for j in same): continue
            position = a+(1 if b>a else -1)
            if not lo<=position<=hi or abs(a-b)<2: continue
            cut = self.pins[k]+(position-a)*(1 if axis==0 else W)
            block = self.block.copy()
            for n in range(y,W if forward>0 else -1,forward):
                t = cut+(n-y)*step
                block[t] = block[t+N] = 1
            r = self.find(k,block,ZERO,cap)
            if r and r.cost>self.starts[k].cost+EPS:
                self.add(k,r)
                options.append((k,r,block))
        return options

    def around(self,rng,cap,stop):
        detours = self.rear_paths(cap)
        if not detours: return
        for k,r,block in detours:
            if stop(): break
            paths = self.starts.copy()
            paths[k] = r
            walls = [self.block]*6
            walls[k] = block
            for mode in (0,2):
                a = self.negotiate(rng,cap,36,mode,stop,seed=paths,rate=3.,walls=walls)
                if a:
                    self.improve(a,rng)
                    break
        a = self.recombine(cap,cap)
        if a: return self.improve(a,rng)

    def negotiate(self,rng,cap,rounds,mode,stop,seed=None,rate=1.,limits=None,walls=None):
        # Negotiate tile use, charging both current congestion and a
        # persistent history price. Each search also respects the
        # prescribed upper limit on the physical cost of its own loop.
        if walls is None: walls = [self.block]*6
        starts = self.starts if mode else self.fast
        if limits is None: limits = [cap]*6
        paths = list(seed or starts)
        for k,r in enumerate(paths):
            if r.cost > limits[k]+EPS:
                if self.starts[k].cost > limits[k]+EPS: return
                paths[k] = self.starts[k]
        occ = [0] * (2*N+1)
        w = ZERO.copy()
        for r in paths:
            for i in r.cells: occ[i] += 1
        for it in range(rounds):
            if it%4==0 and stop(): return
            conflicts = [{t for t in r.cells if occ[t]>1} for r in paths]
            indices = [i for i,c in enumerate(conflicts) if c]
            if not indices: return self.save(paths)
            for t in set.union(*conflicts): w[t] += (1.5+.15*it)*rate
            rng.shuffle(indices)
            if it%4==3: indices = rng.sample(range(6),6)
            load = (6.+.5*it)*rate
            for k in indices:
                for t in paths[k].cells: occ[t] -= 1
                for j,r in enumerate(paths):
                    if j!=k:
                        for t in r.cells: w[t] += load
                r = self.find(k,walls[k],w,limits[k],rng.random()<.5,mode)
                if r is not None: paths[k] = self.add(k,r)
                for t in paths[k].cells: occ[t] += 1
                for j,r in enumerate(paths):
                    if j!=k:
                        for t in r.cells: w[t] -= load
        if all(occ[i]<=1 for r in paths for i in r.cells): return self.save(paths)

    def best(self,floor=0,cap=INF):
        return min((x for x in self.answers.values() if x.top<=cap+EPS),
                   key=lambda x:36*max(floor,x.top)+x.total,default=None)

    def recombine(self,floor,cap,nodes=3000):
        # Exact branch-and-bound on a small archive of routes. Tile-to-
        # route bitsets provide conflict tests with no pairwise matrices.
        domains = []
        routes = []
        for group in self.pool:
            options = sorted((r for r in group.values() if r.cost<=cap+EPS),
                             key=lambda x:x.cost)
            if not options: return
            domains.append(((1<<len(options))-1)<<len(routes))
            routes.extend(options)
        masks = {}
        for j,r in enumerate(routes):
            bit = 1<<j
            for t in r.cells: masks[t] = masks.get(t,0) | bit
        conflicts = []
        for r in routes:
            a = 0
            for t in r.cells: a |= masks[t]
            conflicts.append(a)
        incumbent = self.best(floor,cap)
        limit = 36*max(floor,incumbent.top)+incumbent.total if incumbent else INF
        paths = [None]*6
        def branch(masks_,top,total):
            nonlocal nodes,limit,incumbent
            nodes -= 1
            if not masks_:
                value = 36*top+total
                if value < limit-EPS:
                    limit = value
                    incumbent = self.save(paths)
                return
            lb,high = total,top
            for _,mask in masks_:
                if not mask: return
                r = routes[(mask & -mask).bit_length()-1]
                lb += r.cost
                high = max(high,r.cost)
            if lb+36*high >= limit-EPS: return
            k,m = min(masks_,key=lambda kv:kv[1].bit_count())
            rest = [(j,g) for j,g in masks_ if j!=k]
            lb -= routes[(m & -m).bit_length()-1].cost
            while m and nodes>0:
                bit = m & -m
                i = bit.bit_length()-1
                r = routes[i]
                if lb+r.cost+36*max(high,r.cost) >= limit-EPS: break
                paths[k] = r
                allowed = ~conflicts[i]
                branch([(j,g & allowed) for j,g in rest],max(top,r.cost),total+r.cost)
                m -= bit
        branch(list(enumerate(domains)),floor,0)
        return incumbent

    def cbs(self,rng,cap,floor,stop,steps=200):
        # Branch on one lane-specific collision. Independent shortest
        # routes give lower bounds while a tiny tie-break price tends
        # to keep a new path clear of the five unchanged ones.
        initial = self.best(floor,cap)
        goal = 36*max(floor,initial.top)+initial.total if initial else INF
        if self.lb[0]>cap+EPS: return initial
        q = []
        serial = 0
        visited = set()
        w = ZERO.copy()
        def enqueue(paths,rules):
            nonlocal goal,serial,initial
            high = max(x.cost for x in paths)
            value = 36*max(high,floor)+sum(x.cost for x in paths)
            if value >= goal-EPS: return
            occupied = {}
            clashes = []
            for k,r in enumerate(paths):
                for t in r.cells:
                    j = occupied.get(t)
                    if j is not None: clashes.append((k,j,t))
                    occupied[t] = k
            if not clashes:
                goal = value
                initial = self.save(paths)
                return
            serial += 1
            heappush(q,(value+5*len(clashes),serial,value,paths,rules,clashes))
        enqueue(self.starts,[frozenset()]*6)
        for _ in range(steps):
            if not q or stop(): break
            _,_,value,paths,rules,clashes = heappop(q)
            if value >= goal-EPS: continue
            i,j,t = rng.choice(clashes)
            for k in (i,j):
                bans = rules.copy()
                bans[k] = bans[k] | {t}
                sig = tuple(bans)
                if sig in visited: continue
                visited.add(sig)
                block = self.block.copy()
                for x in bans[k]: block[x] = 1
                for h,a in enumerate(paths):
                    if h!=k:
                        for x in a.cells: w[x] = .001
                r = self.find(k,block,w,min(cap,paths[k].cost+goal-value),rng.random()<.5)
                for a in paths:
                    for x in a.cells: w[x] = 0.
                if not r or not bans[k].isdisjoint(r.cells): continue
                child = paths.copy()
                child[k] = self.add(k,r)
                enqueue(child,bans)
        return initial


    def hard_refine(self,answer,cap,rng,stop,foreign=None,maxfree=4):
        # Find a compatible set of paths for a small neighborhood while
        # fixing the surrounding routes. Include the other driver regions
        # when repairing conflicts between adjacent modules.
        from itertools import combinations,permutations
        frozen = self.block.copy()
        mandatory = set()
        if foreign:
            if not foreign.isdisjoint(self.foot): return
            for k,r in enumerate(answer.paths):
                if not foreign.isdisjoint(r.cells): mandatory.add(k)
            if not mandatory: return answer
            if len(mandatory)>maxfree: return
            for i in foreign: frozen[i]=1
        excess = [r.cost-s.cost for r,s in zip(answer.paths,self.starts)]
        best = None if mandatory else answer
        for size in range(max(1,len(mandatory)),min(maxfree,4)+1):
            sets = [a for a in combinations(range(6),size) if mandatory.issubset(a) and (mandatory or any(excess[k]>EPS for k in a))]
            sets.sort(key=lambda a:-sum(excess[k] for k in a))
            for a in sets:
                if stop(): return best
                locked = frozen.copy()
                total = answer.total
                for k,r in enumerate(answer.paths):
                    if k in a:
                        total -= excess[k]
                    else:
                        for i in r.cells: locked[i]=1
                if best and total>=best.total-EPS: continue
                orders = list(permutations(a))
                if size>=4: rng.shuffle(orders)
                for perm in orders[:10]:
                    if stop(): return best
                    for rev in (False,True):
                        paths = list(answer.paths)
                        block = locked.copy()
                        cost = total
                        for k in perm:
                            cutoff = min(cap,best.total-cost+self.starts[k].cost-2*EPS) if best else cap
                            choice = self.find(k,block,ZERO,cutoff,rev)
                            if choice is None: break
                            self.add(k,choice)
                            paths[k] = choice
                            cost += choice.cost-self.starts[k].cost
                            for i in choice.cells: block[i] = 1
                        else:
                            best = self.save(paths)
                            if best.total<=self.lb[1]+EPS: return best
        return best

def exact_gap(s,r):
    if set(s)==set(r): return 0.
    if within_one(s,r): return 1.
    def directed(a,b):
        return max((min((XY[i][0]-XY[j][0])**2+(XY[i][1]-XY[j][1])**2+9*(i//F!=j//F)
                        for j in b) for i in set(a)-set(b)),default=0)
    return math.sqrt(max(directed(s,r),directed(r,s)))

def legacy_module(b,m):
    a = b["legacy"]
    site = a["sites"][m]
    choice = b["modules"][m]["sites"][site]
    cells = choice["body"] + choice["pins"]
    paths = []
    for i in range(6*m,6*m+6):
        s,r = a["signal"][i],a["return"][i]
        loss = span(s[0],s[-1])+trace_cost(s)+trace_cost(r)+150*exact_gap(s,r)
        paths.append(route(loss,s,r))
    return layout(site,set(paired_cells(cells,cells)),paths)


def combine(groups):
    # Discard dominated choices with identical use of the region shared
    # between modules, then select a compatible layout from each group.
    regions = [set().union(*(a.cells for a in g)) for g in groups]
    options = []
    for i,g in enumerate(groups):
        foreign = set().union(*(x for j,x in enumerate(regions) if j!=i))
        frontier = {}
        keep = []
        for a in sorted(g,key=lambda x:(x.top,x.total)):
            cross = frozenset(foreign.intersection(a.cells))
            if a.total < frontier.get(cross,INF)-EPS:
                frontier[cross] = a.total
                keep.append((a,cross))
        options.append(keep)
    n = len(groups)
    tops = [0.]*(n+1)
    sums = [0.]*(n+1)
    for i in reversed(range(n)):
        tops[i] = max(tops[i+1],min(a.top for a,c in options[i]))
        sums[i] = sums[i+1]+min(a.total for a,c in options[i])
    for i in range(n):
        options[i].sort(key=lambda p:36*max(p[0].top,tops[0])+p[0].total)
    score = INF
    answer = None
    def visit(i,used,top,total,partial):
        nonlocal score,answer
        if i==n:
            answer = partial
            score = top*36+total
            return
        for a,mask in options[i]:
            h = max(top,a.top)
            s = total+a.total
            if s+sums[i+1]+36*max(h,tops[i+1]) >= score-EPS: continue
            if used.isdisjoint(mask):
                visit(i+1,used|mask,h,s,partial+[a])
    visit(0,set(),0,0,[])
    return answer

class Deadline:
    def __init__(self, cpu, wall):
        self.cpu,self.wall = cpu,wall
    def left(self):
        return min(self.cpu-time.process_time(), self.wall-time.monotonic())
    def __call__(self):
        return self.left()<=0
    def slice(self,seconds):
        return Deadline(min(self.cpu,time.process_time()+seconds),
                        min(self.wall,time.monotonic()+seconds))

class Solver:
    def __init__(self,b,stop):
        self.stop = stop
        self.rng = random.Random(413)
        self.grid = Grid(b)
        self.legacy = [legacy_module(b,m) for m in range(4)]
        self.group = []
        for m,mod in enumerate(b["modules"]):
            group = []
            for i,s in enumerate(mod["sites"]):
                if stop(): break
                if not set(s["body"]+s["pins"]).isdisjoint(set(b["locked"])|self.grid.sources): continue
                if any(self.grid.block[t] or self.grid.block[t+N] for t in s["pins"]): continue
                p = Placement(self.grid,i,m,s)
                if p.lb[0] < INF: group.append(p)
            self.group.append(group)
        low = [[x.lb for x in g]+[(a.top,a.total)] for g,a in zip(self.group,self.legacy)]
        levels = sorted(set(x for g in low for x,y in g))
        floor = max(min(x for x,y in g) for g in low)
        bounds = []
        for t in levels:
            if t<floor: continue
            costs = [min(y for x,y in g if x<=t) for g in low]
            bounds.append((36*t+sum(costs),t,costs))
        self.lb,self.floor,_ = min(bounds)
        for i,g in enumerate(self.group):
            for p in g:
                p.est,p.target = min((cost-costs[i]+p.lb[1],t) for cost,t,costs in bounds if t>=p.lb[0])
            g.sort(key=lambda p:p.est)

    def best(self):
        groups = [[a]+[x for p in g for x in p.answers.values()]
                  for g,a in zip(self.group,self.legacy)]
        return combine(groups)

    def greedy(self,p,cap,n=4):
        rng = self.rng
        first = sorted(range(6),key=lambda k:p.starts[k].cost,reverse=True)
        for j in range(n):
            seq = first if j==0 else first[::-1] if j==1 else rng.sample(range(6),6)
            a = p.greedy(seq,cap,0 if j%3 else 1,j%2)
            if a and a.total <= p.lb[1]+EPS: return

    def repair(self,combo,stop):
        """Try a cheaper local placement and reroute across its boundary."""
        for i,g in enumerate(self.group):
            peak = max(a.top for a in combo)
            other = [x for j,x in enumerate(combo) if j!=i]
            floor = max(x.top for x in other)
            fixed = set().union(*(x.cells for x in other))
            for p in g:
                if stop(): return combo
                score = combo[i].total + 36*peak
                if p.lb[1]+36*max(floor,p.lb[0])>=score-EPS: continue
                candidate = p.best(floor,peak)
                if candidate is None: continue
                cap = max(floor,candidate.top)
                if candidate.total+36*cap>=score-EPS: continue
                if not fixed.isdisjoint(candidate.cells):
                    p.hard_refine(candidate,cap,self.rng,stop.slice(.12),fixed,3)
                    for j,a in enumerate(combo):
                        if j==i or candidate.cells.isdisjoint(a.cells): continue
                        q = next((q for q in self.group[j] if q.site==a.site),None)
                        if q is not None:
                            mask = set(candidate.cells)
                            for k,x in enumerate(combo):
                                if k!=i and k!=j: mask.update(x.cells)
                            q.hard_refine(a,cap,self.rng,stop.slice(.08),mask,3)
            combo = self.best()
        return combo

    def solve(self):
        rng,stop = self.rng,self.stop
        # Each placement is ranked by the best possible board cost if
        # all other modules could attain their independent path costs.
        for g in self.group:
            for p in g[:4]:
                if stop(): return self.best()
                self.greedy(p,p.target+90,7)
        # A severe crossing may require an extra excursion. If needed,
        # build a feasible alternative before optimizing the tight bounds.
        for i,g in enumerate(self.group):
            if not g or any(p.answers for p in g) or stop(): continue
            for p in g[:3]:
                if stop(): break
                upper = min(1400,max(self.legacy[i].top,p.target+460))
                self.greedy(p,upper,4)
                if p.answers: break
        current = self.best()
        # Try to meet the estimated minimax target before accepting
        # detours on a critical path.
        for g in sorted(self.group,key=lambda g:-g[0].lb[0] if g else INF):
            for p in g[:3]:
                if stop(): return current
                if p.est>=objective(current)-EPS: continue
                got = p.best(p.target,p.target)
                if got is not None and got.total<=p.lb[1]+EPS: break
                if p is g[0] and (got is None or got.total>p.lb[1]+70):
                    p.around(rng,p.target,stop.slice(1.35))
                for mode,rate in ((0,2.),(2,1.),(1,4.)):
                    a = p.negotiate(rng,p.target,60,mode,stop,rate=rate)
                    if a:
                        a = p.improve(a,rng)
                        if a.total<=p.lb[1]+EPS: break
                    if stop(): break
                a = p.recombine(p.target,p.target)
                current = self.best()
                if a is not None and a.total<=p.lb[1]+EPS: break
        current = self.repair(current,stop)
        # Spend remaining effort on sites that could improve the actual
        # score, tightening both the peak cost and individual detours.
        for turn in range(8):
            if stop() or objective(current)<=self.lb+EPS: break
            peak = max(a.top for a in current)
            jobs = []
            for i,g in enumerate(self.group):
                for p in g:
                    if p.est>=objective(current)-EPS: continue
                    improve_peak = current[i].top>=peak-EPS and p.lb[0]<peak-EPS
                    gain = current[i].total-p.lb[1]-36*max(0,p.lb[0]-peak)
                    if gain<EPS and not improve_peak: continue
                    if turn>2 and gain<48 and not improve_peak: continue
                    jobs.append((p.est,p.idx,p.site,p,improve_peak))
            jobs.sort()
            if not jobs: break
            for _,_,_,p,improve_peak in jobs[:10]:
                if stop(): break
                peak = max(a.top for a in current)
                if p.est>=objective(current)-EPS: continue
                cap = max(peak,p.lb[0])
                if improve_peak:
                    cap = min(cap-2*EPS,p.target+[16,0,8,INF,8,0,32,INF][turn])
                    cap = max(p.lb[0],cap)
                elif turn%4==1:
                    cap = p.target
                a = p.best(cap,cap)
                if a and a.total<=p.lb[1]+EPS: continue
                quota = min(1.2,max(.15,stop.left()/max(2,len(jobs))))
                limit = stop.slice(quota)
                mode = (2,0,1,2,1,0,2,1)[turn]
                rate = (3.,1.4,.7,2.,5.,2.8,1.1,6.)[turn]
                limits = None
                seed = None
                if turn>=2 and a:
                    extras = sorted((a.paths[k].cost-p.starts[k].cost,k) for k in range(6))
                    trouble = [k for d,k in reversed(extras) if d>EPS]
                    if trouble:
                        k = trouble[(turn//2)%len(trouble)]
                        limits = [cap]*6
                        limits[k] = max(p.starts[k].cost,a.paths[k].cost-(8 if turn%2 else 24))
                        if turn%2: seed = a.paths
                r = p.negotiate(rng,cap,86,mode,limit,seed=seed,rate=rate,limits=limits)
                if r: p.improve(r,rng)
                if turn in (0,2,5) and not limit():
                    p.cbs(rng,cap,cap,limit,150+turn*32)
                a = p.recombine(cap,cap,5000)
                if a:
                    a = p.improve(a,rng)
                    if turn in (1,4) and not limit():
                        p.hard_refine(a,cap,rng,limit,maxfree=turn+2)
                        p.recombine(cap,cap,5000)
                current = self.best()
            current = self.repair(current,stop)
        return current


def legal(board,out):
    occupied = set(board["locked"])
    pins = []
    modules = board["modules"]
    links = board["links"]
    if len(out["sites"])!=len(modules): return False
    for m,j in zip(modules,out["sites"]):
        s = m["sites"][j]
        shape = set(s["body"]+s["pins"])
        if not occupied.isdisjoint(shape): return False
        occupied.update(shape)
        pins.extend(s["pins"])
    occupied -= set(pins) | {l["sink"] for l in links}
    for lane,pad in (("signal","sink"),("return","source")):
        paths = out[lane]
        if len(paths)!=len(pins): return False
        banned = occupied | set(board[lane+"_block"])
        terminals = set(pins) | {l[pad] for l in links}
        for start,l,path in zip(pins,links,paths):
            if not path or path[0]!=start or path[-1]!=l[pad]: return False
            if len(path)!=len(set(path)) or not banned.isdisjoint(path): return False
            if not terminals.isdisjoint(path[1:-1]): return False
            if any(type(t) is not int or not 0<=t<N for t in path): return False
            if any(all(u!=v for u,_ in NB[t]) for t,v in zip(path,path[1:])): return False
            banned.update(path)
    return True

def design(board,stop=None):
    if stop is None: stop = Deadline(time.process_time()+19.,time.monotonic()+20.)
    if stop.left()<1.0: return board["legacy"]
    solver = Solver(board,stop)
    out = to_json(solver.solve())
    return out if legal(board,out) else board["legacy"]


# EVOLVE-BLOCK-END
if __name__ == "__main__":
    boards = json.loads(Path("boards.json").read_text())
    result = {}
    deadline = Deadline(80.,START_WALL+83.)
    for i,board in enumerate(boards):
        seconds = min(23.,deadline.left()/(len(boards)-i))
        result[board["name"]] = design(board,deadline.slice(seconds))
    Path("submission.json").write_text(json.dumps(result,separators=(",",":")))
