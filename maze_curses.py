#!/usr/bin/env python
import sys
import random
import argparse
import signal
import time
import heapq
import dataclasses
from collections import deque

try:
    import curses
except Exception:
    print("This program needs 'curses'. On Windows: pip install windows-curses", file=sys.stderr)
    raise

_terminate = False
def _on_term(signum, frame):
    global _terminate
    _terminate = True

DIRS = ((-1,0),(1,0),(0,-1),(0,1))  # cardinal neighbours: W E N S
CELL_H = 2   # screen rows per maze cell
CELL_W = 3   # screen cols per maze cell

# -------------------- Maze core --------------------
class Maze:
    def __init__(self, width, height, seed=None, charset='ascii', algorithm='dfs', generate_now=True):
        self.width  = max(1, int(width))
        self.height = max(1, int(height))
        self.charset = charset
        self.algorithm = algorithm
        self.rng = random.Random(seed)
        self.seed = seed

        self.top_walls  = [[True]*self.width  for _ in range(self.height)]
        self.left_walls = [[True]*self.width  for _ in range(self.height)]
        self.visited    = [[False]*self.width for _ in range(self.height)]

        self.open_right_rows  = set()
        self.open_bottom_cols = set()

        self.entry_side = self.entry_idx = None
        self.exit_side  = self.exit_idx  = None
        self.start_cell = self.end_cell  = None

        self._solution = None
        self.dist_to_exit = None
        self.opt_length = None

        if generate_now: self.generate()

    def generate(self, on_step=None):
        if self.algorithm == 'dfs':      self._gen_dfs(on_step)
        elif self.algorithm == 'prim':   self._gen_prim(on_step)
        elif self.algorithm == 'kruskal':self._gen_kruskal(on_step)
        else:                            self._gen_dfs(on_step)

        self.entry_side, self.entry_idx = self._pick_border_hole()
        self._open_hole(self.entry_side, self.entry_idx)
        self.start_cell = self._adjacent_cell_from_hole(self.entry_side, self.entry_idx)

        ex, ey = self._pick_furthest_border_cell(self.start_cell)
        side, idx = self._hole_from_border_cell(ex, ey)
        cand = self._sides_touching_cell(ex, ey)
        if self.entry_side in cand and len(cand) > 1:
            for s in cand:
                if s != self.entry_side:
                    side = s
                    idx = (ex if s in ('top','bottom') else ey)
                    break
        if side == self.entry_side and idx == self.entry_idx:
            alt = [s for s in cand if s != self.entry_side]
            if alt:
                s = alt[0]; side = s; idx = (ex if s in ('top','bottom') else ey)
            else:
                if side in ('top','bottom') and self.width > 1:  idx = (idx+1) % self.width
                elif side in ('left','right') and self.height>1: idx = (idx+1) % self.height
                else:
                    side = {'top':'bottom','bottom':'top','left':'right','right':'left'}[side]

        self.exit_side, self.exit_idx = side, idx
        self._open_hole(self.exit_side, self.exit_idx)
        self.end_cell = (ex, ey)
        self._solution = None

        d = self.distance_field_to(self.end_cell)
        self.dist_to_exit = d
        sx, sy = self.start_cell
        self.opt_length = d[sy][sx] if d and d[sy][sx] is not None else None

    def _gen_dfs(self, on_step=None):
        self.visited = [[False]*self.width for _ in range(self.height)]
        sx, sy = self.rng.randrange(self.width), self.rng.randrange(self.height)
        stack = [(sx, sy)]
        self.visited[sy][sx] = True
        dirs_all = [(0,-1,'top'),(0,1,'top'),(-1,0,'left'),(1,0,'left')]
        while stack:
            x, y = stack[-1]
            dirs = dirs_all[:]; self.rng.shuffle(dirs)
            advanced = False
            for dx, dy, w in dirs:
                nx, ny = x+dx, y+dy
                if 0<=nx<self.width and 0<=ny<self.height and not self.visited[ny][nx]:
                    if w == 'top':
                        if dy == -1: self.top_walls[y][x] = False
                        else:        self.top_walls[ny][nx] = False
                    else:
                        if dx == -1: self.left_walls[y][x] = False
                        else:        self.left_walls[ny][nx] = False
                    self.visited[ny][nx] = True
                    stack.append((nx,ny))
                    advanced = True
                    if on_step: on_step(x,y,nx,ny)
                    break
            if not advanced: stack.pop()

    def _gen_prim(self, on_step=None):
        self.visited = [[False]*self.width for _ in range(self.height)]
        def nbrs(cx,cy):
            for dx,dy,w in [(0,-1,'top'),(0,1,'top'),(-1,0,'left'),(1,0,'left')]:
                nx,ny=cx+dx,cy+dy
                if 0<=nx<self.width and 0<=ny<self.height: yield nx,ny,w,dx,dy
        sx,sy = self.rng.randrange(self.width), self.rng.randrange(self.height)
        self.visited[sy][sx] = True
        F=[]
        for nx,ny,w,dx,dy in nbrs(sx,sy): F.append((sx,sy,nx,ny,w,dx,dy))
        while F:
            i=self.rng.randrange(len(F)); x,y,nx,ny,w,dx,dy=F.pop(i)
            if self.visited[ny][nx] and self.visited[y][x]: continue
            if not self.visited[ny][nx]:
                cx,cy=x,y; tx,ty=nx,ny; tw,wdx,wdy=w,dx,dy
            else:
                cx,cy=nx,ny; tx,ty=x,y; tw,wdx,wdy=w,-dx,-dy
            if tw=='top':
                if wdy==-1: self.top_walls[cy][cx]=False
                else:       self.top_walls[ty][tx]=False
            else:
                if wdx==-1: self.left_walls[cy][cx]=False
                else:       self.left_walls[ty][tx]=False
            self.visited[ty][tx]=True
            for nx2,ny2,w2,dx2,dy2 in nbrs(tx,ty):
                if not self.visited[ny2][nx2]: F.append((tx,ty,nx2,ny2,w2,dx2,dy2))
            if on_step: on_step(cx,cy,tx,ty)

    def _gen_kruskal(self, on_step=None):
        parent={}; rank={}
        def fnd(a):
            while parent[a]!=a:
                parent[a]=parent[parent[a]]; a=parent[a]
            return a
        def uni(a,b):
            ra,rb=fnd(a),fnd(b)
            if ra==rb: return False
            if rank[ra]<rank[rb]: parent[ra]=rb
            elif rank[ra]>rank[rb]: parent[rb]=ra
            else: parent[rb]=ra; rank[ra]+=1
            return True
        for y in range(self.height):
            for x in range(self.width):
                parent[(x,y)]=(x,y); rank[(x,y)]=0
        edges=[]
        for y in range(self.height):
            for x in range(self.width):
                if x+1<self.width:  edges.append((x,y,x+1,y,'left'))
                if y+1<self.height: edges.append((x,y,x,y+1,'top'))
        self.rng.shuffle(edges)
        for x1,y1,x2,y2,w in edges:
            if uni((x1,y1),(x2,y2)):
                if w=='left': self.left_walls[y2][x2]=False
                else:         self.top_walls[y2][x2]=False
                if on_step: on_step(x1,y1,x2,y2)
        for y in range(self.height):
            for x in range(self.width):
                self.visited[y][x]=True

    def _pick_border_hole(self):
        side = self.rng.choice(['top','bottom','left','right'])
        idx  = self.rng.randrange(self.width if side in ('top','bottom') else self.height)
        return side, idx
    def _adjacent_cell_from_hole(self, side, idx):
        if side=='top': return (idx,0)
        if side=='bottom': return (idx,self.height-1)
        if side=='left': return (0,idx)
        return (self.width-1, idx)
    def _open_hole(self, side, idx):
        if side=='left':   self.left_walls[idx][0]=False
        elif side=='right':self.open_right_rows.add(idx)
        elif side=='top':  self.top_walls[0][idx]=False
        else:              self.open_bottom_cols.add(idx)
    def _hole_from_border_cell(self, x,y):
        if y==0: return ('top',x)
        if y==self.height-1: return ('bottom',x)
        if x==0: return ('left',y)
        return ('right',y)
    def _sides_touching_cell(self,x,y):
        s=[]
        if y==0: s.append('top')
        if y==self.height-1: s.append('bottom')
        if x==0: s.append('left')
        if x==self.width-1: s.append('right')
        return s
    def _can_move(self,x,y,nx,ny):
        if nx==x-1: return not self.left_walls[y][x]
        if nx==x+1: return not self.left_walls[ny][nx]
        if ny==y-1: return not self.top_walls[y][x]
        if ny==y+1: return not self.top_walls[ny][nx]
        return False
    def _pick_furthest_border_cell(self,start):
        sx,sy=start
        seen=[[False]*self.width for _ in range(self.height)]
        dist=[[None]*self.width for _ in range(self.height)]
        q=deque([(sx,sy)]); seen[sy][sx]=True; dist[sy][sx]=0
        while q:
            x,y=q.popleft()
            for dx,dy in DIRS:
                nx,ny=x+dx,y+dy
                if 0<=nx<self.width and 0<=ny<self.height and not seen[ny][nx]:
                    if self._can_move(x,y,nx,ny):
                        seen[ny][nx]=True; dist[ny][nx]=dist[y][x]+1; q.append((nx,ny))
        maxd=-1; C=[]
        for x in range(self.width):
            for y in (0,self.height-1):
                d=dist[y][x]
                if d is None: continue
                if d>maxd: maxd=d; C=[(x,y)]
                elif d==maxd: C.append((x,y))
        for y in range(1,self.height-1):
            for x in (0,self.width-1):
                d=dist[y][x]
                if d is None: continue
                if d>maxd: maxd=d; C=[(x,y)]
                elif d==maxd: C.append((x,y))
        return self.rng.choice(C) if C else start

    def _solve_path(self):
        (sx,sy),(ex,ey)=self.start_cell,self.end_cell
        q=deque([(sx,sy)]); seen={(sx,sy)}; parent={}
        while q:
            x,y=q.popleft()
            if (x,y)==(ex,ey): break
            for dx,dy in DIRS:
                nx,ny=x+dx,y+dy
                if 0<=nx<self.width and 0<=ny<self.height and (nx,ny) not in seen and self._can_move(x,y,nx,ny):
                    seen.add((nx,ny)); parent[(nx,ny)]=(x,y); q.append((nx,ny))
        if (ex,ey) not in parent and (sx,sy)!=(ex,ey): return []
        path=[(ex,ey)]; cur=(ex,ey)
        while cur!=(sx,sy):
            cur=parent[cur]; path.append(cur)
        path.reverse(); return path

    def ensure_solution(self):
        if self._solution is None: self._solution=self._solve_path()

    def distance_field_to(self, target):
        tx, ty = target
        dist = [[None]*self.width for _ in range(self.height)]
        q = deque()
        dist[ty][tx] = 0
        q.append((tx, ty))
        while q:
            x, y = q.popleft()
            for dx, dy in DIRS:
                nx, ny = x+dx, y+dy
                if 0 <= nx < self.width and 0 <= ny < self.height:
                    if dist[ny][nx] is None and self._can_move(x, y, nx, ny):
                        dist[ny][nx] = dist[y][x] + 1
                        q.append((nx, ny))
        return dist

    def render_lines(self, overlay_solution=False, charset=None):
        if charset is None: charset=self.charset
        uni = (charset=='unicode')
        HSEG = '──' if uni else '--'
        VBAR = '│'  if uni else '|'
        PATH_L = '·' if uni else '.'
        junc = self._junction_unicode if uni else self._junction_ascii

        top_arrow    = '▿' if uni else 'v'
        bottom_arrow = '▵' if uni else '^'
        left_arrow   = '◂' if uni else '<'
        right_arrow  = '▸' if uni else '>'

        lines=[]
        sol=set()
        if overlay_solution:
            self.ensure_solution(); sol=set(self._solution)

        es, ei = self.entry_side, self.entry_idx
        xs, xi = self.exit_side,  self.exit_idx

        def is_hole(side, idx, x_or_y):
            return (side is not None) and (idx is not None) and (idx == x_or_y)

        def horiz(y):
            s=''
            for x in range(self.width):
                h_left  = (x>0 and self.top_walls[y][x-1])
                h_right = self.top_walls[y][x]
                v_up    = (y>0 and self.left_walls[y-1][x])
                v_down  = self.left_walls[y][x]
                s += junc(h_left,h_right,v_up,v_down)
                if h_right:
                    s += HSEG
                else:
                    if y == 0 and ( (es=='top' and is_hole(es, ei, x)) or (xs=='top' and is_hole(xs, xi, x)) ):
                        s += (' '+top_arrow) if uni else (top_arrow+' ')
                    else:
                        s += '  '
            h_left  = self.top_walls[y][self.width-1]
            h_right = False
            v_up    = (y>0 and ((y-1) not in self.open_right_rows))
            v_down  = (y not in self.open_right_rows)
            s += junc(h_left,h_right,v_up,v_down)
            return s

        def bottom():
            y=self.height-1; s=''
            for x in range(self.width):
                h_left  = (x>0 and ((x-1) not in self.open_bottom_cols))
                h_right = (x not in self.open_bottom_cols)
                v_up    = self.left_walls[y][x]
                v_down  = False
                s += junc(h_left,h_right,v_up,v_down)
                if h_right:
                    s += HSEG
                else:
                    if (es=='bottom' and is_hole(es, ei, x)) or (xs=='bottom' and is_hole(xs, xi, x)):
                        s += (' '+bottom_arrow) if uni else (bottom_arrow+' ')
                    else:
                        s += '  '
            h_left  = ((self.width-1) not in self.open_bottom_cols)
            h_right = False
            v_up    = (y not in self.open_right_rows)
            v_down  = False
            s += junc(h_left,h_right,v_up,v_down)
            return s

        def middle(y):
            if self.left_walls[y][0]:
                s = VBAR
            else:
                if (es=='left' and is_hole(es, ei, y)) or (xs=='left' and is_hole(xs, xi, y)):
                    s = left_arrow
                else:
                    s = ' '

            sx, sy = self.start_cell if self.start_cell else (-1, -1)
            ex, ey = self.end_cell   if self.end_cell   else (-1, -1)

            for x in range(self.width):
                is_start = (x == sx and y == sy)
                is_end   = (x == ex and y == ey)

                if is_start:
                    s += (' S' if uni else 'S ')
                elif is_end:
                    s += (' E' if uni else 'E ')
                elif (x, y) in sol:
                    s += (' ' + PATH_L) if uni else (PATH_L + ' ')
                else:
                    s += '  '

                if x < self.width - 1:
                    s += VBAR if self.left_walls[y][x+1] else ' '
                else:
                    if y in self.open_right_rows:
                        if (es=='right' and is_hole(es, ei, y)) or (xs=='right' and is_hole(xs, xi, y)):
                            s += right_arrow
                        else:
                            s += ' '
                    else:
                        s += VBAR
            return s

        lines.append(horiz(0))
        for y in range(self.height):
            lines.append(middle(y))
            if y<self.height-1: lines.append(horiz(y+1))
            else:               lines.append(bottom())
        return lines

    @staticmethod
    def _junction_unicode(h_left,h_right,v_up,v_down):
        L,R,U,D = bool(h_left),bool(h_right),bool(v_up),bool(v_down)
        key=(L<<3)|(R<<2)|(U<<1)|D
        table={
            0b0000:' ',
            0b1000:'╴',0b0100:'╶',0b0010:'╵',0b0001:'╷',
            0b1100:'─',0b0011:'│',
            0b1010:'┘',0b1001:'┐',0b0110:'└',0b0101:'┌',
            0b1110:'┴',0b1101:'┬',0b1011:'┤',0b0111:'├',
            0b1111:'┼'
        }
        return table.get(key,'┼')

    @staticmethod
    def _junction_ascii(h_left,h_right,v_up,v_down):
        h = h_left or h_right
        v = v_up   or v_down
        h_ends = h and not (h_left and h_right)
        v_ends = v and not (v_up and v_down)
        if h and v: return '+'
        if h and not v: return '+' if h_ends else '-'
        if v and not h: return '+' if v_ends else '|'
        return ' '

# -------------------- Play state --------------------
@dataclasses.dataclass
class _State:
    m: object = None
    cur_W: int = None
    cur_H: int = None
    cur_seed: int = None
    player: object = dataclasses.field(default_factory=lambda: (0, 0))
    in_hole: str = 'entry'
    trail: list = dataclasses.field(default_factory=list)
    backtracked: set = dataclasses.field(default_factory=set)
    charset: str = 'ascii'
    color_enabled: bool = False
    overlay_solution: bool = False
    show_pruned: bool = False
    show_help: bool = False
    base_lines: list = dataclasses.field(default_factory=list)
    last_wh: tuple = dataclasses.field(default_factory=lambda: (-1, -1))
    auto_mode: bool = False
    auto_step_ms: int = 60
    last_auto_step: float = 0.0
    solver_iter: object = None
    last_event_tag: object = None
    dfs_stack: list = dataclasses.field(default_factory=list)
    dfs_visited: set = dataclasses.field(default_factory=set)
    dfs_order: dict = dataclasses.field(default_factory=dict)
    steps_taken: int = 0
    hint_cell: object = None
    rem_history: object = dataclasses.field(default_factory=lambda: deque(maxlen=5))
    drift_flag: bool = False
    visit_cells: set = dataclasses.field(default_factory=set)
    pruned_cells: set = dataclasses.field(default_factory=set)
    build_anim: bool = False
    build_delay_ms: int = 25
    building: bool = False
    entry_rc: tuple = dataclasses.field(default_factory=lambda: (0, 0))
    exit_rc: tuple = dataclasses.field(default_factory=lambda: (0, 0))

# -------------------- UI helpers --------------------
def size_from_window(maxy,maxx,footer_rows=1,safety_cols=1):
    usable_rows=max(3, maxy-footer_rows)
    usable_cols=max(4, maxx-safety_cols)
    H=max(1,(usable_rows-1)//CELL_H)
    W=max(1,(usable_cols-1)//CELL_W)
    return W,H

def target_dims(maxy,maxx,args,footer_rows):
    if args.width is not None and args.height is not None:
        return max(1,args.width), max(1,args.height)
    return size_from_window(maxy,maxx,footer_rows=footer_rows,safety_cols=1)

# -------------------- Main screen --------------------
def draw_screen(stdscr, args):
    global _terminate
    if hasattr(signal,"SIGINT"):  signal.signal(signal.SIGINT,_on_term)
    if hasattr(signal,"SIGTERM"): signal.signal(signal.SIGTERM,_on_term)

    try:
        curses.curs_set(0)
    except curses.error:
        pass
    curses.noecho(); curses.cbreak()
    stdscr.nodelay(True); stdscr.keypad(True)

    CP_MAZE,CP_TRAIL,CP_PLAYER,CP_OVERLAY,CP_FOOTER,CP_BACK,CP_BUILD,CP_VISIT,CP_PRUNE = 1,2,3,4,5,6,7,8,9

    base_seed = args.seed
    s = _State(
        charset='unicode' if args.charset == 'unicode' else 'ascii',
        overlay_solution=args.solve,
        build_anim=bool(args.build_anim),
        build_delay_ms=max(0, int(args.build_speed)),
        cur_seed=base_seed if base_seed is not None else random.randrange(1 << 30),
    )

    def init_colors():
        if curses.has_colors():
            curses.start_color()
            try: curses.use_default_colors()
            except curses.error: pass
            curses.init_pair(CP_MAZE,    curses.COLOR_CYAN,   -1)
            curses.init_pair(CP_TRAIL,   curses.COLOR_YELLOW, -1)
            curses.init_pair(CP_PLAYER,  curses.COLOR_MAGENTA,-1)
            curses.init_pair(CP_OVERLAY, curses.COLOR_GREEN,  -1)
            curses.init_pair(CP_FOOTER,  curses.COLOR_WHITE,  -1)
            curses.init_pair(CP_BACK,    curses.COLOR_RED,    -1)
            curses.init_pair(CP_BUILD,   curses.COLOR_BLUE,   -1)
            curses.init_pair(CP_VISIT,   curses.COLOR_WHITE,  -1)
            curses.init_pair(CP_PRUNE,   curses.COLOR_WHITE,  -1)
            s.color_enabled = True
    init_colors()

    def attr_maze():    return curses.color_pair(CP_MAZE)    if s.color_enabled else 0
    def attr_trail():   return curses.color_pair(CP_TRAIL)   | (curses.A_BOLD if s.color_enabled else 0)
    def attr_player():  return curses.color_pair(CP_PLAYER)  | (curses.A_BOLD if s.color_enabled else 0)
    def attr_overlay(): return curses.color_pair(CP_OVERLAY) | (curses.A_BOLD if s.color_enabled else 0)
    def attr_footer():  return curses.color_pair(CP_FOOTER)  if s.color_enabled else 0
    def attr_back():    return curses.color_pair(CP_BACK)    | (curses.A_BOLD if s.color_enabled else 0)
    def attr_build():   return curses.color_pair(CP_BUILD)   | (curses.A_BOLD if s.color_enabled else 0)
    def attr_visit():   return curses.color_pair(CP_VISIT)   | (curses.A_DIM  if s.color_enabled else 0)
    def attr_prune():   return curses.color_pair(CP_PRUNE)   | (curses.A_DIM  if s.color_enabled else 0)

    def cell_to_screen(x,y): return 1+CELL_H*y, 1+CELL_W*x
    def entrance_screen_rc():
        if s.m.entry_side=='left':  return (1+CELL_H*s.m.entry_idx, 0)
        if s.m.entry_side=='right': return (1+CELL_H*s.m.entry_idx, CELL_W*s.m.width)
        if s.m.entry_side=='top':   return (0, CELL_W*s.m.entry_idx+1)
        return (CELL_H*s.m.height, CELL_W*s.m.entry_idx+1)
    def exit_screen_rc():
        if s.m.exit_side=='left':  return (1+CELL_H*s.m.exit_idx, 0)
        if s.m.exit_side=='right': return (1+CELL_H*s.m.exit_idx, CELL_W*s.m.width)
        if s.m.exit_side=='top':   return (0, CELL_W*s.m.exit_idx+1)
        return (CELL_H*s.m.height, CELL_W*s.m.exit_idx+1)

    def draw_char(r,c,ch,attr=0):
        try: stdscr.addstr(r,c,ch,attr)
        except curses.error: pass

    def paint_base(maxy,maxx,footer_rows):
        stdscr.clear()
        limit=max(0,maxy-footer_rows)
        for row,line in enumerate(s.base_lines[:limit]):
            try: stdscr.addstr(row,0,line[:max(0,maxx-1)], attr_maze())
            except curses.error: pass
    def rebuild_base_lines(footer_rows):
        s.base_lines = s.m.render_lines(False, s.charset)
    def repaint_all(maxy,maxx,footer_rows):
        rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows); stdscr.refresh()

    def footer_text():
        size_str=f"{s.cur_W}x{s.cur_H}" if (s.cur_W and s.cur_H) else ""
        cs="uni" if s.charset=='unicode' else "asc"
        opt = rem = best = delta = ""
        if s.m and getattr(s.m, 'dist_to_exit', None) and s.m.start_cell and s.m.end_cell:
            px, py = s.player if s.in_hole is None else s.m.start_cell
            rem_val = s.m.dist_to_exit[py][px] if s.m.dist_to_exit else None
            opt_len = s.m.opt_length
            if rem_val is not None and opt_len is not None:
                best_fin = s.steps_taken + rem_val
                delta_val = best_fin - opt_len
                opt = f" Opt:{opt_len}"
                rem = f" Rem:{rem_val}"
                best = f" Best:{best_fin}"
                delta = f" Δ:{delta_val}"
        nudge = " ↑Δ" if s.drift_flag else ""
        return (f"{size_str} {cs} alg:{args.algorithm} solver:{args.solver} "
                f"C:{int(s.color_enabled)} O:{int(s.overlay_solution)} G:{int(s.show_pruned)} "
                f"A:{int(s.auto_mode)} spd:{s.auto_step_ms}ms BA:{int(s.build_anim)} bspd:{s.build_delay_ms}ms"
                f"{opt}{rem}{best}{delta}{nudge}")

    def needed_footer_rows(maxx):
        width=max(0,maxx-1); text=footer_text()
        if width==0: return 1
        return 1 if len(text)<=width else 2

    def paint_overlay_if_needed():
        if s.overlay_solution and s.m:
            s.m.ensure_solution()
            for (x,y) in s.m._solution:
                r,c = cell_to_screen(x,y)
                if s.charset=='unicode': draw_char(r,c+1,'·',attr_overlay())
                else:                    draw_char(r,c,'.', attr_overlay())

    # ----- Dead-end pruning -----
    def neighbors_open(x,y):
        for dx,dy in DIRS:
            nx,ny=x+dx,y+dy
            if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(x,y,nx,ny):
                yield (nx,ny)

    def compute_pruned_cells():
        if not s.m or s.m.start_cell is None or s.m.end_cell is None:
            return set()
        deg = [[0]*s.m.width for _ in range(s.m.height)]
        for y in range(s.m.height):
            for x in range(s.m.width):
                deg[y][x] = sum(1 for _ in neighbors_open(x,y))
        sx,sy = s.m.start_cell; ex,ey = s.m.end_cell
        q=deque(); pruned=set()
        for y in range(s.m.height):
            for x in range(s.m.width):
                if (x,y) in [(sx,sy),(ex,ey)]: continue
                if deg[y][x] <= 1: q.append((x,y))
        while q:
            x,y=q.popleft()
            if (x,y) in [(sx,sy),(ex,ey)] or (x,y) in pruned: continue
            if deg[y][x] <= 1:
                pruned.add((x,y))
                for nx,ny in neighbors_open(x,y):
                    deg[ny][nx] -= 1
                    if (nx,ny) not in pruned and (nx,ny) not in [(sx,sy),(ex,ey)] and deg[ny][nx] <= 1:
                        q.append((nx,ny))
        return pruned

    def paint_pruned_if_needed():
        if not s.show_pruned or not s.m: return
        uni = (s.charset == 'unicode')
        mark = '×' if uni else 'x'
        for (x,y) in s.pruned_cells:
            r,c = cell_to_screen(x,y)
            if uni: draw_char(r, c+1, mark, attr_prune())
            else:   draw_char(r, c,   mark, attr_prune())

    def draw_trail_char(x,y):
        r,c=cell_to_screen(x,y)
        if s.charset=='unicode': draw_char(r,c+1,'·',attr_trail())
        else:                    draw_char(r,c,'.', attr_trail())
    def draw_visit_char(x,y):
        r,c=cell_to_screen(x,y)
        if s.charset=='unicode': draw_char(r,c+1,'·',attr_visit())
        else:                    draw_char(r,c,'.', attr_visit())
    def draw_backtrack_char(x,y):
        r,c=cell_to_screen(x,y)
        if s.charset=='unicode': draw_char(r,c+1,'·',attr_back())
        else:                    draw_char(r,c,'.', attr_back())
    def draw_player_char(x,y):
        r,c=cell_to_screen(x,y)
        if s.charset=='unicode': draw_char(r,c+1,'●',attr_player())
        else:                    draw_char(r,c,'@', attr_player())
    def draw_player_in_hole(rc):
        r,c=rc; draw_char(r,c,'●' if s.charset=='unicode' else '@', attr_player())
    def restore_cell(x,y):
        r,c=cell_to_screen(x,y)
        if 0<=r<len(s.base_lines):
            line=s.base_lines[r]
            if 0<=c<len(line):   draw_char(r,c,  line[c],   attr_maze())
            if 0<=c+1<len(line): draw_char(r,c+1,line[c+1], attr_maze())
    def restore_at(r,c):
        if 0<=r<len(s.base_lines):
            line=s.base_lines[r]
            if 0<=c<len(line): draw_char(r,c,line[c],attr_maze())

    # ---- Build animation ----
    def run_build_animation():
        paused = False
        last_paint_ms = 0.0

        def _repaint_frontier(r1,c1,r2,c2):
            draw_char(r1,c1,s.base_lines[r1][c1],attr_build())
            if c1+1<len(s.base_lines[r1]): draw_char(r1,c1+1,s.base_lines[r1][c1+1],attr_build())
            draw_char(r2,c2,s.base_lines[r2][c2],attr_build())
            if c2+1<len(s.base_lines[r2]): draw_char(r2,c2+1,s.base_lines[r2][c2+1],attr_build())

        def on_step(x,y,nx,ny):
            nonlocal last_paint_ms, paused
            maxy,maxx=stdscr.getmaxyx()
            footer_rows=needed_footer_rows(maxx)
            rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
            r1,c1=cell_to_screen(x,y); r2,c2=cell_to_screen(nx,ny)
            _repaint_frontier(r1,c1,r2,c2)

            now_ms = time.time()*1000.0
            if now_ms - last_paint_ms > 16.6:
                draw_footer(maxy,maxx); stdscr.refresh()
                last_paint_ms = now_ms

            t0=time.time()*1000.0
            while True:
                if _terminate: return
                ch_local=stdscr.getch()
                if ch_local==curses.KEY_RESIZE:
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    _repaint_frontier(r1,c1,r2,c2)
                    draw_footer(maxy,maxx); stdscr.refresh()
                elif ch_local in (ord('q'),ord('Q'), 27): raise KeyboardInterrupt
                elif ch_local in (ord(' '),): raise StopIteration
                elif ch_local in (ord('p'),ord('P')):
                    paused = not paused; curses.napms(30)
                elif ch_local in (ord('u'),ord('U')):
                    s.charset='ascii' if s.charset=='unicode' else 'unicode'
                    if s.m: s.m.charset=s.charset
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    _repaint_frontier(r1,c1,r2,c2)
                    draw_footer(maxy,maxx); stdscr.refresh()
                elif ch_local in (ord('c'),ord('C')):
                    s.color_enabled=not s.color_enabled
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    _repaint_frontier(r1,c1,r2,c2)
                    draw_footer(maxy,maxx); stdscr.refresh()
                elif ch_local==ord('{'): s.build_delay_ms=min(2000,s.build_delay_ms+10)
                elif ch_local==ord('}'): s.build_delay_ms=max(0,s.build_delay_ms-10)

                if paused:
                    curses.napms(15); continue
                if time.time()*1000.0-t0>=s.build_delay_ms: break

        try:
            s.m.generate(on_step=on_step)
        except StopIteration:
            s.m = Maze(s.cur_W,s.cur_H,seed=s.cur_seed,charset=s.charset,algorithm=args.algorithm,generate_now=True)
        s.pruned_cells = compute_pruned_cells()
        maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
        rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)

    def draw_footer(maxy,maxx):
        try:
            width=max(0,maxx-1); text=footer_text(); fr=needed_footer_rows(maxx)
            if fr==2 and maxy>=2:
                stdscr.addstr(maxy-2,0," "*width,attr_footer())
                stdscr.addstr(maxy-1,0," "*width,attr_footer())
                stdscr.addstr(maxy-2,0,text[:width],attr_footer())
                stdscr.addstr(maxy-1,0,text[width:width*2],attr_footer())
            else:
                stdscr.addstr(maxy-1,0," "*width,attr_footer())
                stdscr.addstr(maxy-1,0,text[:width],attr_footer())
        except curses.error: pass

    def draw_help_screen():
        stdscr.clear()
        lines=[
            "Maze controls (press '?' to close):",
            "",
            " Move:    ←/→/↑/↓   or  H J K L   or  W A S D",
            " Autosolve: SPACE (dfs|astar|left). Red = backtrack (dfs/left).",
            " Overlay:  o  (optimal shortest path overlay)",
            " Hint:     n  (flash next optimal step)",
            " Prune:    g  (shade 'dead-end pruned' cells as ×)",
            " Unicode:  u  (toggle ASCII/Unicode drawing)",
            " Colors:   c  (toggle on/off)",
            " Regen:    r  (respects build animation)",
            " Build:    B toggle; { } speed",
            "           SPACE (during build): skip animation (finish now)",
            "           P (during build): pause/resume build",
            " Auto spd: [ and ] speed",
            " Help:     ?",
            " Quit:     q / ESC",
            "",
            "Notes:",
            " • During BUILD animation only u/c/{/}/SPACE/P/q/ESC/resize work; overlay/move are disabled.",
            " • Footer shows Opt/Rem/Best/Δ (+ ↑Δ if drifting) while you play.",
            " • Player starts in the entry HOLE; step into the maze and out the exit HOLE."
        ]
        try:
            maxy,maxx=stdscr.getmaxyx()
            for i,line in enumerate(lines):
                if i>=maxy-1: break
                stdscr.addstr(i,0,line[:max(0,maxx-1)])
        except curses.error: pass

    # ----- State helpers -----
    def update_drift_flag():
        s.drift_flag = False
        if not (s.m and getattr(s.m, 'dist_to_exit', None)):
            return
        if len(s.rem_history) < 3:
            return
        a, b, c = s.rem_history[-3], s.rem_history[-2], s.rem_history[-1]
        if None not in (a, b, c) and a < b < c:
            px, py = s.player if s.in_hole is None else s.m.start_cell
            rem_now = s.m.dist_to_exit[py][px]
            if rem_now is not None and s.m.opt_length is not None:
                delta_now = (s.steps_taken + rem_now) - s.m.opt_length
                s.drift_flag = (delta_now > 0)

    def clear_hint():
        if s.hint_cell is not None:
            hx, hy = s.hint_cell
            restore_cell(hx, hy)
            s.hint_cell = None

    def reset_drift():
        s.rem_history.clear()
        s.drift_flag = False

    def rebuild_background(maxy,maxx,footer_rows):
        s.show_help=False; s.solver_iter=None; s.auto_mode=False; s.last_event_tag=None
        s.steps_taken=0; s.hint_cell=None; reset_drift()
        s.visit_cells.clear()
        W,H = target_dims(maxy,maxx,args,footer_rows)
        s.cur_W,s.cur_H=W,H
        s.m = Maze(W,H,seed=s.cur_seed,charset=s.charset,algorithm=args.algorithm,generate_now=not s.build_anim)
        if s.build_anim:
            s.building=True; run_build_animation(); s.building=False
        else:
            repaint_all(maxy,maxx,footer_rows)
        s.pruned_cells = compute_pruned_cells()
        s.player=s.m.start_cell; s.trail=[]; s.backtracked=set()
        s.dfs_stack=[]; s.dfs_visited=set(); s.dfs_order={}
        s.in_hole='entry'; s.entry_rc=entrance_screen_rc(); s.exit_rc=exit_screen_rc()
        draw_player_in_hole(s.entry_rc)
        if s.overlay_solution: paint_overlay_if_needed()
        paint_pruned_if_needed()

    def redraw_from_same_maze(maxy,maxx,footer_rows):
        repaint_all(maxy,maxx,footer_rows)
        if s.overlay_solution: paint_overlay_if_needed()
        paint_pruned_if_needed()
        for (vx,vy) in s.visit_cells: draw_visit_char(vx,vy)
        for (bx,by) in s.backtracked: draw_backtrack_char(bx,by)
        for (x,y) in s.trail: draw_trail_char(x,y)
        if s.in_hole=='entry': draw_player_in_hole(s.entry_rc)
        elif s.in_hole=='exit': draw_player_in_hole(s.exit_rc)
        else: draw_player_char(*s.player)

    # ----- Movement -----
    def vector_into_from_side(side): return {'left':(1,0),'right':(-1,0),'top':(0,1),'bottom':(0,-1)}[side]

    def move_from_entry_hole(dx,dy):
        if (dx,dy)!=vector_into_from_side(s.m.entry_side): return False
        restore_at(*s.entry_rc); s.in_hole=None; draw_player_char(*s.m.start_cell)
        s.steps_taken=0
        clear_hint(); reset_drift()
        return True

    def move_into_exit_hole_if_possible(dx,dy):
        if (dx,dy)!=vector_into_from_side(s.m.exit_side): return False
        restore_cell(*s.player); draw_trail_char(*s.player)
        if s.player not in s.trail: s.trail.append(s.player)
        s.in_hole='exit'; draw_player_in_hole(s.exit_rc); clear_hint()
        s.drift_flag=False
        return True

    def try_move(dx,dy):
        if not s.m: return False
        if s.in_hole=='entry':
            if move_from_entry_hole(dx,dy): s.player=s.m.start_cell; return True
            return False
        if s.in_hole=='exit': return False
        x,y=s.player
        if (x,y)==s.m.end_cell and move_into_exit_hole_if_possible(dx,dy): return True
        nx,ny=x+dx,y+dy
        if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(x,y,nx,ny):
            restore_cell(x,y); draw_trail_char(x,y)
            if (x,y) not in s.trail: s.trail.append((x,y))
            s.player=(nx,ny); draw_player_char(nx,ny)
            s.steps_taken += 1
            if s.m and getattr(s.m, 'dist_to_exit', None):
                s.rem_history.append(s.m.dist_to_exit[ny][nx])
                update_drift_flag()
            if s.hint_cell is not None:
                hx, hy = s.hint_cell; restore_cell(hx, hy); s.hint_cell = None
            return True
        return False

    # ----- DFS auto -----
    def dfs_neighbors(x,y):
        if (x,y) not in s.dfs_order:
            nbrs=[]
            for dx,dy in DIRS:
                nx,ny=x+dx,y+dy
                if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(x,y,nx,ny):
                    nbrs.append((nx,ny))
            random.shuffle(nbrs); s.dfs_order[(x,y)]=nbrs
        return s.dfs_order[(x,y)]

    def dfs_step():
        if not s.m: return False
        if s.in_hole=='entry':
            restore_at(*s.entry_rc); s.in_hole=None; s.player=s.m.start_cell; draw_player_char(*s.player)
            s.dfs_stack=[s.m.start_cell]; s.dfs_visited.add(s.m.start_cell); return True
        if s.in_hole=='exit': return False
        if not s.dfs_stack:
            s.dfs_stack=[s.m.start_cell]; s.dfs_visited.add(s.m.start_cell)
            s.player=s.m.start_cell; draw_player_char(*s.player); return True
        cx,cy=s.dfs_stack[-1]
        if (cx,cy)==s.m.end_cell:
            restore_cell(cx,cy); draw_trail_char(cx,cy)
            if (cx,cy) not in s.trail: s.trail.append((cx,cy))
            s.in_hole='exit'; draw_player_in_hole(s.exit_rc); return False
        nbrs=dfs_neighbors(cx,cy); advanced=False
        while nbrs and not advanced:
            nx,ny=nbrs.pop(0)
            if (nx,ny) not in s.dfs_visited:
                restore_cell(cx,cy); draw_trail_char(cx,cy)
                if (cx,cy) not in s.trail: s.trail.append((cx,cy))
                s.dfs_stack.append((nx,ny)); s.dfs_visited.add((nx,ny))
                s.player=(nx,ny); draw_player_char(nx,ny); advanced=True
        if advanced: return True
        if len(s.dfs_stack)>1:
            restore_cell(cx,cy); s.backtracked.add((cx,cy)); draw_backtrack_char(cx,cy)
            if (cx,cy) in s.trail: s.trail.remove((cx,cy))
            s.dfs_stack.pop(); px,py=s.dfs_stack[-1]; s.player=(px,py); draw_player_char(px,py); return True
        return False

    # ----- Generator solvers -----
    def gen_astar_steps():
        sx, sy = s.m.start_cell
        ex, ey = s.m.end_cell
        def h(x, y): return abs(x-ex)+abs(y-ey)
        openh = [(h(sx,sy), 0, (sx,sy))]
        g = {(sx,sy): 0}; parent = {(sx,sy): None}
        closed = set(); marked = set()
        while openh:
            f, cg, (x,y) = heapq.heappop(openh)
            if (x,y) in closed: continue
            closed.add((x,y))
            if (x,y) not in marked:
                yield ('visit', (x,y)); marked.add((x,y))
            if (x,y)==(ex,ey): break
            for dx,dy in DIRS:
                nx, ny = x+dx, y+dy
                if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(x,y,nx,ny):
                    ng = cg+1
                    if ng < g.get((nx,ny), 1e9):
                        g[(nx,ny)]=ng; parent[(nx,ny)]=(x,y)
                        heapq.heappush(openh, (ng+h(nx,ny), ng, (nx,ny)))
                        if (nx,ny) not in marked:
                            yield ('visit', (nx,ny)); marked.add((nx,ny))
        path=[]; cur=(ex,ey)
        if cur not in parent and (sx,sy)!=(ex,ey):
            yield ('done', None); return
        while cur is not None:
            path.append(cur); cur=parent.get(cur)
        path.reverse()
        yield ('enter', (sx,sy))
        for step_cell in path[1:]: yield ('step', step_cell)
        yield ('exit', None); yield ('done', None)

    def gen_left_hand_steps():
        side_vec = {'N':(0,-1),'E':(1,0),'S':(0,1),'W':(-1,0)}
        order_left = {
            'N':['W','N','E','S'], 'E':['N','E','S','W'],
            'S':['E','S','W','N'], 'W':['S','W','N','E'],
        }
        opposite = {'N':'S','S':'N','E':'W','W':'E'}
        side_to_heading = {'top':'S','bottom':'N','left':'E','right':'W'}
        heading = side_to_heading[s.m.entry_side]
        x, y = s.m.start_cell
        yield ('enter', (x,y))
        path_stack = [(x,y)]
        while True:
            if (x,y)==s.m.end_cell:
                yield ('exit', None); yield ('done', None); return
            moved=False
            for dircode in order_left[heading]:
                dx,dy=side_vec[dircode]; nx,ny=x+dx,y+dy
                if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(x,y,nx,ny):
                    heading=dircode
                    if len(path_stack)>=2 and (nx,ny)==path_stack[-2]:
                        yield ('backtrack', (x,y))
                        path_stack.pop(); x,y=nx,ny
                        yield ('step', (x,y))
                    else:
                        path_stack.append((nx,ny)); x,y=nx,ny
                        yield ('step', (x,y))
                    moved=True; break
            if not moved:
                heading=opposite[heading]

    # ----- Main loop -----
    while not _terminate:
        ch=stdscr.getch()
        if ch != -1 and s.building:
            continue

        if ch in (ord('q'),ord('Q'), 27): break

        elif ch in (ord('?'),):
            s.show_help = not s.show_help
            maxy,maxx=stdscr.getmaxyx()
            if s.show_help:
                draw_help_screen(); draw_footer(maxy,maxx); stdscr.refresh(); continue
            else:
                footer_rows=needed_footer_rows(maxx); redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('c'),ord('C')):
            s.color_enabled=not s.color_enabled
            clear_hint(); reset_drift()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('o'),ord('O')):
            s.auto_mode=False; s.solver_iter=None; s.last_event_tag=None
            for (tx,ty) in s.trail: restore_cell(tx,ty)
            s.trail=[]
            for (bx,by) in s.backtracked: restore_cell(bx,by)
            s.backtracked=set(); s.visit_cells.clear()
            if s.in_hole=='exit': restore_at(*s.exit_rc)
            elif s.in_hole=='entry': restore_at(*s.entry_rc)
            else: restore_cell(*s.player)
            clear_hint(); reset_drift()
            s.in_hole='entry'; s.entry_rc=entrance_screen_rc()
            s.overlay_solution = not s.overlay_solution
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('g'),ord('G')):
            s.show_pruned = not s.show_pruned
            for (tx,ty) in s.trail: restore_cell(tx,ty)
            for (bx,by) in s.backtracked: restore_cell(bx,by)
            s.visit_cells.clear()
            if s.in_hole=='exit': restore_at(*s.exit_rc)
            elif s.in_hole=='entry': restore_at(*s.entry_rc)
            else: restore_cell(*s.player)
            clear_hint(); reset_drift()
            s.trail=[]; s.backtracked=set()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('u'),ord('U')):
            s.charset='ascii' if s.charset=='unicode' else 'unicode'
            if s.m: s.m.charset=s.charset
            clear_hint(); reset_drift()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('r'),ord('R')):
            s.auto_mode=False; s.solver_iter=None; s.last_event_tag=None
            for (tx,ty) in s.trail: restore_cell(tx,ty)
            s.trail=[]
            for (bx,by) in s.backtracked: restore_cell(bx,by)
            s.backtracked=set(); s.visit_cells.clear()
            clear_hint(); reset_drift(); s.steps_taken=0
            s.cur_seed = (random.randrange(1<<30) if base_seed is None else s.cur_seed+1)
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            rebuild_background(maxy,maxx,footer_rows)

        elif ch==ord('['): s.auto_step_ms=min(2000,s.auto_step_ms+20)
        elif ch==ord(']'): s.auto_step_ms=max(5,s.auto_step_ms-20)
        elif ch==ord('{'): s.build_delay_ms=min(2000,s.build_delay_ms+10)
        elif ch==ord('}'): s.build_delay_ms=max(0,s.build_delay_ms-10)
        elif ch in (ord('B'),): s.build_anim = not s.build_anim

        elif ch in (curses.KEY_UP,ord('w'),ord('W'),ord('k'),ord('K')):    try_move(0,-1)
        elif ch in (curses.KEY_DOWN,ord('s'),ord('S'),ord('j'),ord('J')):  try_move(0,+1)
        elif ch in (curses.KEY_LEFT,ord('a'),ord('A'),ord('h'),ord('H')):  try_move(-1,0)
        elif ch in (curses.KEY_RIGHT,ord('d'),ord('D'),ord('l'),ord('L')): try_move(+1,0)

        elif ch in (curses.KEY_BACKSPACE,127,8):
            if s.in_hole=='exit':
                restore_at(*s.exit_rc); s.in_hole=None; s.player=s.m.end_cell
                draw_player_char(*s.player); clear_hint(); reset_drift()
            elif s.trail:
                restore_cell(*s.player); s.player=s.trail.pop(); draw_player_char(*s.player); clear_hint()
                s.steps_taken = max(0, s.steps_taken - 1)
                if s.m and getattr(s.m, 'dist_to_exit', None):
                    px, py = (s.player if s.in_hole is None else s.m.start_cell)
                    s.rem_history.append(s.m.dist_to_exit[py][px])
                    update_drift_flag()
            else:
                if s.in_hole is None and s.m and s.player==s.m.start_cell:
                    restore_cell(*s.player); s.in_hole='entry'
                    s.entry_rc=entrance_screen_rc(); draw_player_in_hole(s.entry_rc)
                    clear_hint(); reset_drift(); s.steps_taken=0

        elif ch == ord(' '):
            s.last_event_tag=None
            for (tx,ty) in s.trail: restore_cell(tx,ty)
            for (bx,by) in s.backtracked: restore_cell(bx,by)
            if s.in_hole is None: restore_cell(*s.player)
            elif s.in_hole=='exit': restore_at(*s.exit_rc)
            s.visit_cells.clear()
            clear_hint(); reset_drift()
            if s.show_pruned:
                s.show_pruned=False
                maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                redraw_from_same_maze(maxy,maxx,footer_rows)
            if s.overlay_solution:
                s.overlay_solution=False
                maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                redraw_from_same_maze(maxy,maxx,footer_rows)
            s.trail=[]; s.backtracked=set(); s.dfs_stack=[]; s.dfs_visited=set(); s.dfs_order={}
            s.steps_taken=0
            s.in_hole='entry'; s.entry_rc=entrance_screen_rc(); s.exit_rc=exit_screen_rc()
            draw_player_in_hole(s.entry_rc)
            s.auto_mode = not s.auto_mode
            s.last_auto_step=0.0; s.last_event_tag=None
            if s.auto_mode:
                s.solver_iter=None
                if args.solver=='astar':  s.solver_iter=gen_astar_steps()
                elif args.solver=='left': s.solver_iter=gen_left_hand_steps()

        elif ch == ord('n'):
            if s.m and getattr(s.m, 'dist_to_exit', None) and s.in_hole is None:
                px, py = s.player
                curd = s.m.dist_to_exit[py][px] if s.m.dist_to_exit else None
                if curd is not None and curd > 0:
                    best_next = None
                    for dx, dy in DIRS:
                        nx, ny = px+dx, py+dy
                        if 0<=nx<s.m.width and 0<=ny<s.m.height and s.m._can_move(px,py,nx,ny):
                            d = s.m.dist_to_exit[ny][nx]
                            if d is not None and d==curd-1:
                                best_next=(nx,ny); break
                    if best_next:
                        if s.hint_cell is not None:
                            hx, hy = s.hint_cell; restore_cell(hx, hy)
                        hx, hy = best_next
                        hr, hc = cell_to_screen(hx, hy)
                        if s.charset=='unicode': draw_char(hr, hc+1, '·', attr_overlay())
                        else:                    draw_char(hr, hc,   '.', attr_overlay())
                        s.hint_cell = best_next

        elif ch==curses.KEY_RESIZE:
            s.last_wh=(-1,-1); clear_hint(); reset_drift()

        if s.show_help:
            maxy,maxx=stdscr.getmaxyx()
            draw_help_screen(); draw_footer(maxy,maxx); stdscr.refresh(); curses.napms(15); continue

        maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
        if (maxy,maxx)!=s.last_wh or s.m is None:
            rebuild_background(maxy,maxx,footer_rows); s.last_wh=(maxy,maxx)

        if s.auto_mode and s.m:
            now=time.time()*1000.0
            if s.last_auto_step==0.0 or (now-s.last_auto_step)>=s.auto_step_ms:
                if args.solver=='dfs':
                    dfs_step()
                else:
                    try:
                        tag,payload = next(s.solver_iter)
                        if tag=='visit':
                            x,y=payload; draw_visit_char(x,y); s.visit_cells.add((x,y)); s.last_event_tag='visit'
                        elif tag=='enter':
                            restore_at(*s.entry_rc); s.in_hole=None
                            x,y=payload; s.player=(x,y); draw_player_char(x,y)
                            s.last_event_tag='enter'
                        elif tag in ('path','step'):
                            nx,ny=payload
                            if s.in_hole is None:
                                ox,oy=s.player
                                if s.last_event_tag != 'backtrack':
                                    restore_cell(ox,oy); draw_trail_char(ox,oy)
                                    if (ox,oy) not in s.trail: s.trail.append((ox,oy))
                            s.player=(nx,ny); draw_player_char(nx,ny)
                            s.last_event_tag='step'
                        elif tag=='backtrack':
                            bx,by=payload; restore_cell(bx,by); draw_backtrack_char(bx,by)
                            if (bx,by) in s.trail: s.trail.remove((bx,by))
                            s.last_event_tag='backtrack'
                        elif tag=='exit':
                            s.in_hole='exit'; draw_player_in_hole(s.exit_rc); s.last_event_tag='exit'
                        elif tag=='done':
                            s.auto_mode=False; s.last_event_tag='done'
                    except StopIteration:
                        s.auto_mode=False; s.last_event_tag='done'
                s.last_auto_step=now

        draw_footer(maxy,maxx); stdscr.refresh(); curses.napms(15)

def main():
    ap = argparse.ArgumentParser(
        description="Curses maze with build animation and multiple solvers. Use '?' for help."
    )
    ap.add_argument('--solve', action='store_true', help='overlay optimal path (off by default)')
    ap.add_argument('--seed', type=int, default=None, help='random seed (stable until r)')
    ap.add_argument('--width', type=int, default=None, help='maze width (cells); requires --height too')
    ap.add_argument('--height', type=int, default=None, help='maze height (cells); requires --width too')
    ap.add_argument('--charset', choices=['ascii','unicode'], default='ascii', help='drawing charset')
    ap.add_argument('--algorithm', choices=['dfs','prim','kruskal'], default='dfs', help='generation algorithm')
    ap.add_argument('--solver', choices=['dfs','astar','left'], default='dfs', help='algorithm used by SPACE autosolve')
    ap.add_argument('--build-anim', action='store_true', help='animate generation')
    ap.add_argument('--build-speed', type=int, default=25, help='ms per carve during build animation')
    ap.add_argument('--print', action='store_true', help='render once to stdout and exit')
    args = ap.parse_args()

    if (args.width is None) ^ (args.height is None):
        ap.error("when specifying --width or --height, you must specify BOTH --width and --height")
    if args.width is not None and args.width<1: args.width=1
    if args.height is not None and args.height<1: args.height=1

    if args.print:
        W = args.width if args.width is not None else 31
        H = args.height if args.height is not None else 17
        m = Maze(W, H, seed=args.seed, charset=args.charset, algorithm=args.algorithm, generate_now=True)
        lines = m.render_lines(overlay_solution=args.solve, charset=args.charset)
        for ln in lines:
            print(ln.rstrip())
        return

    try:
        curses.wrapper(draw_screen, args)
    except KeyboardInterrupt:
        pass

if __name__=='__main__':
    main()
