#!/usr/bin/env python3
import sys
import random
import argparse
import signal
import time
import heapq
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

# -------------------- Maze core --------------------
class Maze:
    def __init__(self, width, height, seed=None, charset='ascii', algorithm='dfs', generate_now=True):
        self.width  = max(1, int(width))
        self.height = max(1, int(height))
        self.charset = charset
        self.algorithm = algorithm
        if seed is not None: random.seed(seed)
        self.seed = seed

        # Only store top and left walls
        self.top_walls  = [[True]*self.width  for _ in range(self.height)]
        self.left_walls = [[True]*self.width  for _ in range(self.height)]
        self.visited    = [[False]*self.width for _ in range(self.height)]

        # Outer frame holes (right & bottom tracked separately)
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

        # entry/exit as HOLES on the frame; player starts in entry hole
        self.entry_side, self.entry_idx = self._pick_border_hole()
        self._open_hole(self.entry_side, self.entry_idx)
        self.start_cell = self._adjacent_cell_from_hole(self.entry_side, self.entry_idx)

        ex, ey = self._pick_furthest_border_cell(self.start_cell)
        side, idx = self._hole_from_border_cell(ex, ey)
        cand = self._sides_touching_cell(ex, ey)
        if self.entry_side in cand and len(cand) > 1:  # avoid same side if possible
            for s in cand:
                if s != self.entry_side:
                    side = s
                    idx = (ex if s in ('top','bottom') else ey)
                    break
        # hard guarantee entrance != exit perimeter spot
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

        # Precompute distance field to exit and optimal length (for HUD/hints)
        d = self.distance_field_to(self.end_cell)
        self.dist_to_exit = d
        sx, sy = self.start_cell
        self.opt_length = d[sy][sx] if d and d[sy][sx] is not None else None

    # ---- Generators (iterative) ----
    def _gen_dfs(self, on_step=None):
        self.visited = [[False]*self.width for _ in range(self.height)]
        sx, sy = random.randrange(self.width), random.randrange(self.height)
        stack = [(sx, sy)]
        self.visited[sy][sx] = True
        dirs_all = [(0,-1,'top'),(0,1,'top'),(-1,0,'left'),(1,0,'left')]
        while stack:
            x, y = stack[-1]
            dirs = dirs_all[:]; random.shuffle(dirs)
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
        sx,sy = random.randrange(self.width), random.randrange(self.height)
        self.visited[sy][sx] = True
        F=[]
        for nx,ny,w,dx,dy in nbrs(sx,sy): F.append((sx,sy,nx,ny,w,dx,dy))
        while F:
            i=random.randrange(len(F)); x,y,nx,ny,w,dx,dy=F.pop(i)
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
        random.shuffle(edges)
        for x1,y1,x2,y2,w in edges:
            if uni((x1,y1),(x2,y2)):
                if w=='left': self.left_walls[y2][x2]=False
                else:         self.top_walls[y2][x2]=False
                if on_step: on_step(x1,y1,x2,y2)
        for y in range(self.height):
            for x in range(self.width):
                self.visited[y][x]=True

    # ---- Helpers ----
    def _pick_border_hole(self):
        side = random.choice(['top','bottom','left','right'])
        idx  = random.randrange(self.width if side in ('top','bottom') else self.height)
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
            for dx,dy in [(-1,0),(1,0),(0,-1),(0,1)]:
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
        return random.choice(C) if C else start

    def _solve_path(self):
        (sx,sy),(ex,ey)=self.start_cell,self.end_cell
        q=deque([(sx,sy)]); seen={(sx,sy)}; parent={}
        while q:
            x,y=q.popleft()
            if (x,y)==(ex,ey): break
            for dx,dy in [(-1,0),(1,0),(0,-1),(0,1)]:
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

    # ---- New: BFS distance field to a target cell ----
    def distance_field_to(self, target):
        """BFS distances (in steps) from every cell to target (x,y). Returns 2D list with ints or None."""
        tx, ty = target
        dist = [[None]*self.width for _ in range(self.height)]
        q = deque()
        dist[ty][tx] = 0
        q.append((tx, ty))
        while q:
            x, y = q.popleft()
            for dx, dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                nx, ny = x+dx, y+dy
                if 0 <= nx < self.width and 0 <= ny < self.height:
                    if dist[ny][nx] is None and self._can_move(x, y, nx, ny):
                        dist[ny][nx] = dist[y][x] + 1
                        q.append((nx, ny))
        return dist

    # ---- Rendering ----
    def render_lines(self, overlay_solution=False, charset=None):
        if charset is None: charset=self.charset
        uni = (charset=='unicode')
        HSEG = '──' if uni else '--'
        VBAR = '│'  if uni else '|'
        PATH_L = '·' if uni else '.'
        junc = self._junction_unicode if uni else self._junction_ascii

        # Chevrons for border holes
        top_arrow    = '▿' if uni else 'v'
        bottom_arrow = '▵' if uni else '^'
        left_arrow   = '◂' if uni else '<'
        right_arrow  = '▸' if uni else '>'

        lines=[]
        sol=set()
        if overlay_solution:
            self.ensure_solution(); sol=set(self._solution)

        # convenience local vars for holes
        es, ei = self.entry_side, self.entry_idx
        xs, xi = self.exit_side,  self.exit_idx

        def is_hole(side, idx, x_or_y):
            return (side is not None) and (idx is not None) and (idx == x_or_y)

        def horiz(y):
            """Top/between rows horizontal walls; mark TOP-side hole with chevron."""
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
                    # gap; if it's the very top row and hole at x, place chevron
                    if y == 0 and ( (es=='top' and is_hole(es, ei, x)) or (xs=='top' and is_hole(xs, xi, x)) ):
                        s += (' '+top_arrow) if uni else (top_arrow+' ')
                    else:
                        s += '  '
            # rightmost junction
            h_left  = self.top_walls[y][self.width-1]
            h_right = False
            v_up    = (y>0 and ((y-1) not in self.open_right_rows))
            v_down  = (y not in self.open_right_rows)
            s += junc(h_left,h_right,v_up,v_down)
            return s

        def bottom():
            """Bottom border; mark BOTTOM-side hole with chevron."""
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
            """Row of cells; place S/E; mark LEFT/RIGHT holes with chevrons."""
            # Left border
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
                    # Right border: show chevron when hole row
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

# -------------------- UI helpers --------------------
def size_from_window(maxy,maxx,footer_rows=1,safety_cols=1):
    usable_rows=max(3, maxy-footer_rows)
    usable_cols=max(4, maxx-safety_cols)
    H=max(1,(usable_rows-1)//2)
    W=max(1,(usable_cols-1)//3)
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

    # Some terminals can't hide the cursor; don't crash if so.
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    curses.noecho(); curses.cbreak()
    stdscr.nodelay(True); stdscr.keypad(True)

    # colors
    color_enabled=False
    CP_MAZE,CP_TRAIL,CP_PLAYER,CP_OVERLAY,CP_FOOTER,CP_BACK,CP_BUILD,CP_VISIT,CP_PRUNE = 1,2,3,4,5,6,7,8,9
    def init_colors():
        nonlocal color_enabled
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
            curses.init_pair(CP_VISIT,   curses.COLOR_WHITE,  -1)  # A* visits/frontier (dimmed)
            curses.init_pair(CP_PRUNE,   curses.COLOR_WHITE,  -1)  # dead-end pruning markers (dimmed)
            color_enabled=True
    init_colors()

    charset = 'unicode' if args.charset=='unicode' else 'ascii'
    overlay_solution = args.solve
    show_pruned = False  # dead-end pruning overlay toggle

    base_seed = args.seed
    cur_seed = base_seed if base_seed is not None else random.randrange(1<<30)
    build_anim = bool(args.build_anim)
    build_delay_ms = max(0,int(args.build_speed))
    building = False

    m=None; cur_W=cur_H=None
    player=(0,0); in_hole='entry'
    entry_rc=(0,0); exit_rc=(0,0)
    trail=[]; backtracked=set()
    auto_mode=False; auto_step_ms=60; last_auto_step=0.0
    dfs_stack=[]; dfs_visited=set(); dfs_order={}
    show_help=False
    base_lines=[]; last_wh=(-1,-1)

    # solver generator (for astar/left), None when not running
    solver_iter = None
    last_event_tag = None  # remembers last autosolve event to protect backtrack dots

    # precomputed pruning mask (set of (x,y) to mark), recomputed per maze
    pruned_cells = set()

    # New: player stats / hint
    steps_taken = 0
    hint_cell = None  # (x,y) currently hinted as next optimal step

    # New: drift nudge state (trend on Rem)
    rem_history = deque(maxlen=5)
    drift_flag = False

    def update_drift_flag():
        nonlocal drift_flag
        drift_flag = False
        if not (m and getattr(m, 'dist_to_exit', None)):
            return
        if len(rem_history) < 3:
            return
        a, b, c = rem_history[-3], rem_history[-2], rem_history[-1]
        if None not in (a, b, c) and a < b < c:
            px, py = player if in_hole is None else m.start_cell
            rem_now = m.dist_to_exit[py][px]
            if rem_now is not None and m.opt_length is not None:
                delta_now = (steps_taken - 1 + rem_now) - m.opt_length  # steps_taken already incremented this move
                drift_flag = (delta_now > 0)

    def footer_text():
        size_str=f"{cur_W}x{cur_H}" if (cur_W and cur_H) else ""
        cs="uni" if charset=='unicode' else "asc"

        # HUD: Opt/Rem/Best/Δ
        opt = rem = best = delta = ""
        if m and getattr(m, 'dist_to_exit', None) and m.start_cell and m.end_cell:
            px, py = player if in_hole is None else m.start_cell
            rem_val = m.dist_to_exit[py][px] if m.dist_to_exit else None
            opt_len = m.opt_length
            if rem_val is not None and opt_len is not None:
                best_fin = steps_taken + rem_val
                delta_val = best_fin - opt_len
                opt = f" Opt:{opt_len}"
                rem = f" Rem:{rem_val}"
                best = f" Best:{best_fin}"
                delta = f" Δ:{delta_val}"
        nudge = " ↑Δ" if drift_flag else ""

        return (f"{size_str} {cs} alg:{args.algorithm} solver:{args.solver} "
                f"C:{int(color_enabled)} O:{int(overlay_solution)} G:{int(show_pruned)} "
                f"A:{int(auto_mode)} spd:{auto_step_ms}ms BA:{int(build_anim)} bspd:{build_delay_ms}ms"
                f"{opt}{rem}{best}{delta}{nudge}")

    def needed_footer_rows(maxx):
        width=max(0,maxx-1); text=footer_text()
        if width==0: return 1
        return 1 if len(text)<=width else 2

    def attr_maze():    return curses.color_pair(CP_MAZE)    if color_enabled else 0
    def attr_trail():   return curses.color_pair(CP_TRAIL)   | (curses.A_BOLD if color_enabled else 0)
    def attr_player():  return curses.color_pair(CP_PLAYER)  | (curses.A_BOLD if color_enabled else 0)
    def attr_overlay(): return curses.color_pair(CP_OVERLAY) | (curses.A_BOLD if color_enabled else 0)
    def attr_footer():  return curses.color_pair(CP_FOOTER)  if color_enabled else 0
    def attr_back():    return curses.color_pair(CP_BACK)    | (curses.A_BOLD if color_enabled else 0)
    def attr_build():   return curses.color_pair(CP_BUILD)   | (curses.A_BOLD if color_enabled else 0)
    def attr_visit():   return curses.color_pair(CP_VISIT)   | (curses.A_DIM  if color_enabled else 0)
    def attr_prune():   return curses.color_pair(CP_PRUNE)   | (curses.A_DIM  if color_enabled else 0)

    def cell_to_screen(x,y): return 1+2*y, 1+3*x
    def entrance_screen_rc():
        if m.entry_side=='left':  return (1+2*m.entry_idx, 0)
        if m.entry_side=='right': return (1+2*m.entry_idx, 3*m.width)
        if m.entry_side=='top':   return (0, 3*m.entry_idx+1)
        return (2*m.height, 3*m.entry_idx+1)
    def exit_screen_rc():
        if m.exit_side=='left':  return (1+2*m.exit_idx, 0)
        if m.exit_side=='right': return (1+2*m.exit_idx, 3*m.width)
        if m.exit_side=='top':   return (0, 3*m.exit_idx+1)
        return (2*m.height, 3*m.exit_idx+1)

    def draw_char(r,c,ch,attr=0):
        try: stdscr.addstr(r,c,ch,attr)
        except curses.error: pass

    def paint_base(maxy,maxx,footer_rows):
        stdscr.clear()
        limit=max(0,maxy-footer_rows)
        for row,line in enumerate(base_lines[:limit]):
            try: stdscr.addstr(row,0,line[:max(0,maxx-1)], attr_maze())
            except curses.error: pass
    def rebuild_base_lines(footer_rows):
        nonlocal base_lines
        base_lines = m.render_lines(False, charset)
    def repaint_all(maxy,maxx,footer_rows):
        rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows); stdscr.refresh()

    def paint_overlay_if_needed():
        if overlay_solution and m:
            m.ensure_solution()
            for (x,y) in m._solution:
                r,c = cell_to_screen(x,y)
                if charset=='unicode': draw_char(r,c+1,'·',attr_overlay())
                else:                   draw_char(r,c,'.', attr_overlay())

    # ----- Dead-end pruning helpers -----
    def neighbors_open(x,y):
        for dx,dy in [(-1,0),(1,0),(0,-1),(0,1)]:
            nx,ny=x+dx,y+dy
            if 0<=nx<m.width and 0<=ny<m.height and m._can_move(x,y,nx,ny):
                yield (nx,ny)

    def compute_pruned_cells():
        """Return set of cells eliminated by dead-end filling (excluding start/end)."""
        # If the maze hasn't been generated yet (e.g., during --build-anim), bail out.
        if not m or m.start_cell is None or m.end_cell is None:
            return set()
        from collections import deque as _dq
        deg = [[0]*m.width for _ in range(m.height)]
        for y in range(m.height):
            for x in range(m.width):
                deg[y][x] = sum(1 for _ in neighbors_open(x,y))
        sx,sy = m.start_cell; ex,ey = m.end_cell
        q=_dq()
        pruned=set()
        for y in range(m.height):
            for x in range(m.width):
                if (x,y) in [(sx,sy),(ex,ey)]: continue
                if deg[y][x] <= 1:
                    q.append((x,y))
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
        if not show_pruned or not m: return
        uni = (charset == 'unicode')
        mark = '×' if uni else 'x'
        for (x,y) in pruned_cells:
            r,c = cell_to_screen(x,y)
            if uni: draw_char(r, c+1, mark, attr_prune())
            else:   draw_char(r, c,   mark, attr_prune())

    def draw_trail_char(x,y):
        r,c=cell_to_screen(x,y)
        if charset=='unicode': draw_char(r,c+1,'·',attr_trail())
        else:                   draw_char(r,c,'.', attr_trail())
    def draw_visit_char(x,y):
        r,c=cell_to_screen(x,y)
        if charset=='unicode': draw_char(r,c+1,'·',attr_visit())
        else:                   draw_char(r,c,'.', attr_visit())
    def draw_backtrack_char(x,y):
        r,c=cell_to_screen(x,y)
        if charset=='unicode': draw_char(r,c+1,'·',attr_back())
        else:                   draw_char(r,c,'.', attr_back())
    def draw_player_char(x,y):
        r,c=cell_to_screen(x,y)
        if charset=='unicode': draw_char(r,c+1,'●',attr_player())
        else:                   draw_char(r,c,'@', attr_player())
    def draw_player_in_hole(rc):
        r,c=rc; draw_char(r,c,'●' if charset=='unicode' else '@', attr_player())
    def restore_cell(x,y):
        r,c=cell_to_screen(x,y)
        if 0<=r<len(base_lines):
            line=base_lines[r]
            if 0<=c<len(line):   draw_char(r,c,  line[c],   attr_maze())
            if 0<=c+1<len(line): draw_char(r,c+1,line[c+1], attr_maze())
    def restore_at(r,c):
        if 0<=r<len(base_lines):
            line=base_lines[r]
            if 0<=c<len(line): draw_char(r,c,line[c],attr_maze())

    # ---- Build animation with live u/c/{/}/SPACE/P and FPS throttle ----
    def run_build_animation():
        nonlocal build_delay_ms, color_enabled, charset, m, cur_W, cur_H, cur_seed, pruned_cells
        paused = False
        last_paint_ms = 0.0

        def draw_footer_local(maxy,maxx):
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

        def on_step(x,y,nx,ny):
            nonlocal build_delay_ms, charset, color_enabled, last_paint_ms, paused
            maxy,maxx=stdscr.getmaxyx()
            footer_rows=needed_footer_rows(maxx)
            rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
            r1,c1=cell_to_screen(x,y); r2,c2=cell_to_screen(nx,ny)
            draw_char(r1,c1,base_lines[r1][c1],attr_build())
            if c1+1<len(base_lines[r1]): draw_char(r1,c1+1,base_lines[r1][c1+1],attr_build())
            draw_char(r2,c2,base_lines[r2][c2],attr_build())
            if c2+1<len(base_lines[r2]): draw_char(r2,c2+1,base_lines[r2][c2+1],attr_build())

            now_ms = time.time()*1000.0
            if now_ms - last_paint_ms > 16.6:  # ~60 FPS cap
                draw_footer_local(maxy,maxx); stdscr.refresh()
                last_paint_ms = now_ms

            t0=time.time()*1000.0
            while True:
                if _terminate: return
                ch_local=stdscr.getch()
                if ch_local==curses.KEY_RESIZE:
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    draw_char(r1,c1,base_lines[r1][c1],attr_build())
                    if c1+1<len(base_lines[r1]): draw_char(r1,c1+1,base_lines[r1][c1+1],attr_build())
                    draw_char(r2,c2,base_lines[r2][c2],attr_build())
                    if c2+1<len(base_lines[r2]): draw_char(r2,c2+1,base_lines[r2][c2+1],attr_build())
                    draw_footer_local(maxy,maxx); stdscr.refresh()
                elif ch_local in (ord('q'),ord('Q'), 27): raise KeyboardInterrupt
                elif ch_local in (ord(' '),):  # skip animation: finish immediately
                    raise StopIteration
                elif ch_local in (ord('p'),ord('P')):
                    paused = not paused
                    curses.napms(30)
                elif ch_local in (ord('u'),ord('U')):
                    charset='ascii' if charset=='unicode' else 'unicode'
                    if m: m.charset=charset
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    draw_char(r1,c1,base_lines[r1][c1],attr_build())
                    if c1+1<len(base_lines[r1]): draw_char(r1,c1+1,base_lines[r1][c1+1],attr_build())
                    draw_char(r2,c2,base_lines[r2][c2],attr_build())
                    if c2+1<len(base_lines[r2]): draw_char(r2,c2+1,base_lines[r2][c2+1],attr_build())
                    draw_footer_local(maxy,maxx); stdscr.refresh()
                elif ch_local in (ord('c'),ord('C')):
                    color_enabled=not color_enabled
                    maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                    rebuild_base_lines(footer_rows); paint_base(maxy,maxx,footer_rows)
                    draw_char(r1,c1,base_lines[r1][c1],attr_build())
                    if c1+1<len(base_lines[r1]): draw_char(r1,c1+1,base_lines[r1][c1+1],attr_build())
                    draw_char(r2,c2,base_lines[r2][c2],attr_build())
                    if c2+1<len(base_lines[r2]): draw_char(r2,c2+1,base_lines[r2][c2+1],attr_build())
                    draw_footer_local(maxy,maxx); stdscr.refresh()
                elif ch_local==ord('{'): build_delay_ms=min(2000,build_delay_ms+10)
                elif ch_local==ord('}'): build_delay_ms=max(0,build_delay_ms-10)

                if paused:
                    curses.napms(15)
                    continue

                now=time.time()*1000.0
                if now-t0>=build_delay_ms: break

        try:
            m.generate(on_step=on_step)
        except StopIteration:
            m = Maze(cur_W,cur_H,seed=cur_seed,charset=charset,algorithm=args.algorithm,generate_now=True)
        # recompute pruned mask after generation
        pruned_cells = compute_pruned_cells()
        maxy,maxx=stdscr.getmaxyx()
        footer_rows=needed_footer_rows(maxx)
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
            " Autosolve: SPACE (dfs|as). Red = backtrack (dfs/left).",
            " Overlay:  o  (optimal shortest path overlay)",
            " Hint:     n  (flash next optimal step)",
            " Prune:    g  (shade 'dead-end pruned' cells as ×)",
            " Unicode:  u  (toggle ASCII/Unicode drawing)",
            " Colors:   c  (toggle on/off)",
            " Regen:    r  (respects build animation)",
            " Build:    B toggle; { } speed",
            "           SPACE (during build): skip animation (finish now)",
            "          P (during build): pause/resume build",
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
           for i,line in enumerate(lines):
               if i>=maxy-1: break
               stdscr.addstr(i,0,line[:max(0,maxx-1)])
        except curses.error: pass

    # ----- rebuild/redraw -----
    def clear_hint():
        nonlocal hint_cell
        if hint_cell is not None:
            hx, hy = hint_cell
            restore_cell(hx, hy)
            hint_cell = None

    def reset_drift():
        nonlocal drift_flag
        rem_history.clear()
        drift_flag = False

    def rebuild_background(maxy,maxx,footer_rows):
        nonlocal m,cur_W,cur_H,player,trail,backtracked,building
        nonlocal dfs_stack,dfs_visited,dfs_order,in_hole,entry_rc,exit_rc,show_help,solver_iter,auto_mode,last_event_tag
        nonlocal pruned_cells, steps_taken, hint_cell
        show_help=False; solver_iter=None; auto_mode=False; last_event_tag=None
        steps_taken = 0; hint_cell = None; reset_drift()
        W,H = target_dims(maxy,maxx,args,footer_rows)
        cur_W,cur_H=W,H
        m = Maze(W,H,seed=cur_seed,charset=charset,algorithm=args.algorithm,generate_now=not build_anim)
        if build_anim:
            building=True; run_build_animation(); building=False
        else:
            repaint_all(maxy,maxx,footer_rows)
        # recompute prune mask after the maze is generated
        pruned_cells = compute_pruned_cells()
        player=m.start_cell; trail=[]; backtracked=set()
        dfs_stack=[]; dfs_visited=set(); dfs_order={}
        in_hole='entry'; entry_rc=entrance_screen_rc(); exit_rc=exit_screen_rc()
        draw_player_in_hole(entry_rc)
        if overlay_solution: paint_overlay_if_needed()
        paint_pruned_if_needed()

    def redraw_from_same_maze(maxy,maxx,footer_rows):
        repaint_all(maxy,maxx,footer_rows)
        if overlay_solution: paint_overlay_if_needed()
        paint_pruned_if_needed()
        for (bx,by) in backtracked: draw_backtrack_char(bx,by)
        for (x,y) in trail: draw_trail_char(x,y)
        if in_hole=='entry': draw_player_in_hole(entry_rc)
        elif in_hole=='exit': draw_player_in_hole(exit_rc)
        else: draw_player_char(*player)

    # ----- movement helpers -----
    def vector_into_from_side(side): return {'left':(1,0),'right':(-1,0),'top':(0,1),'bottom':(0,-1)}[side]
    def move_from_entry_hole(dx,dy):
        nonlocal in_hole, steps_taken
        if (dx,dy)!=vector_into_from_side(m.entry_side): return False
        restore_at(*entry_rc); in_hole=None; draw_player_char(*m.start_cell)
        steps_taken = 0  # starting fresh
        clear_hint(); reset_drift()
        return True
    def move_into_exit_hole_if_possible(dx,dy):
        nonlocal in_hole,player, drift_flag
        need=vector_into_from_side(m.exit_side)
        if (dx,dy)!=need: return False
        restore_cell(*player); draw_trail_char(*player)
        if player not in trail: trail.append(player)
        in_hole='exit'; draw_player_in_hole(exit_rc); clear_hint()
        drift_flag = False
        return True
    def try_move(dx,dy):
        nonlocal player, steps_taken, hint_cell
        if not m: return False
        if in_hole=='entry':
            if move_from_entry_hole(dx,dy): player=m.start_cell; return True
            return False
        if in_hole=='exit': return False
        x,y=player
        if (x,y)==m.end_cell and move_into_exit_hole_if_possible(dx,dy): return True
        nx,ny=x+dx,y+dy
        if 0<=nx<m.width and 0<=ny<m.height and m._can_move(x,y,nx,ny):
            restore_cell(x,y); draw_trail_char(x,y)
            if (x,y) not in trail: trail.append((x,y))
            player=(nx,ny); draw_player_char(nx,ny)
            steps_taken += 1
            # drift tracking
            if m and getattr(m, 'dist_to_exit', None):
                rem_val = m.dist_to_exit[ny][nx]
                rem_history.append(rem_val)
                update_drift_flag()
            # Clear any one-step hint after moving
            if hint_cell is not None:
                hx, hy = hint_cell
                restore_cell(hx, hy)
                hint_cell = None
            return True
        return False

    # ----- DFS auto (existing) -----
    def dfs_neighbors(x,y):
        if (x,y) not in dfs_order:
            nbrs=[]
            for dx,dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                nx,ny=x+dx,y+dy
                if 0<=nx<m.width and 0<=ny<m.height and m._can_move(x,y,nx,ny):
                    nbrs.append((nx,ny))
            random.shuffle(nbrs); dfs_order[(x,y)]=nbrs
        return dfs_order[(x,y)]
    def dfs_step():
        nonlocal player,in_hole,dfs_stack,backtracked
        if not m: return False
        if in_hole=='entry':
            restore_at(*entry_rc); in_hole=None; player=m.start_cell; draw_player_char(*player)
            dfs_stack=[m.start_cell]; dfs_visited.add(m.start_cell); return True
        if in_hole=='exit': return False
        if not dfs_stack:
            dfs_stack=[m.start_cell]; dfs_visited.add(m.start_cell); player=m.start_cell; draw_player_char(*player); return True
        cx,cy=dfs_stack[-1]
        if (cx,cy)==m.end_cell:
            restore_cell(cx,cy); draw_trail_char(cx,cy)
            if (cx,cy) not in trail: trail.append((cx,cy))
            in_hole='exit'; draw_player_in_hole(exit_rc); return False
        nbrs=dfs_neighbors(cx,cy); advanced=False
        while nbrs and not advanced:
            nx,ny=nbrs.pop(0)
            if (nx,ny) not in dfs_visited:
                restore_cell(cx,cy); draw_trail_char(cx,cy)
                if (cx,cy) not in trail: trail.append((cx,cy))
                dfs_stack.append((nx,ny)); dfs_visited.add((nx,ny))
                player=(nx,ny); draw_player_char(nx,ny); advanced=True
        if advanced: return True
        if len(dfs_stack)>1:
            restore_cell(cx,cy); backtracked.add((cx,cy)); draw_backtrack_char(cx,cy)
            if (cx,cy) in trail: trail.remove((cx,cy))
            dfs_stack.pop(); px,py=dfs_stack[-1]; player=(px,py); draw_player_char(px,py); return True
        return False

    # ----- New solvers (step generators) -----
    def gen_astar_steps():
        """
        Visual A*: show expanding branches as 'visit' dots during search,
        then animate @ along the final shortest path once found.
        """
        sx, sy = m.start_cell
        ex, ey = m.end_cell

        def h(x, y):
            return abs(x - ex) + abs(y - ey)

        openh = [(h(sx, sy), 0, (sx, sy))]
        g = {(sx, sy): 0}
        parent = {(sx, sy): None}
        closed = set()
        marked = set()  # cells already drawn as visited/frontier

        # SEARCH PHASE: sprout visit dots
        while openh:
            f, cg, (x, y) = heapq.heappop(openh)
            if (x, y) in closed:
                continue
            closed.add((x, y))

            if (x, y) not in marked:
                yield ('visit', (x, y))
                marked.add((x, y))

            if (x, y) == (ex, ey):
                break

            for dx,dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                nx, ny = x + dx, y + dy
                if 0 <= nx < m.width and 0 <= ny < m.height and m._can_move(x, y, nx, ny):
                    ng = cg + 1
                    if ng < g.get((nx, ny), 1e9):
                        g[(nx, ny)] = ng
                        parent[(nx, ny)] = (x, y)
                        heapq.heappush(openh, (ng + h(nx, ny), ng, (nx, ny)))
                        if (nx, ny) not in marked:
                            yield ('visit', (nx, ny))
                            marked.add((nx, ny))

        # ANIMATION PHASE: now walk the final path
        path = []
        cur = (ex, ey)
        if cur not in parent and (sx, sy) != (ex, ey):
            yield ('done', None); return
        while cur is not None:
            path.append(cur)
            cur = parent.get(cur)
        path.reverse()

        yield ('enter', (sx, sy))
        for step_cell in path[1:]:
            yield ('step', step_cell)
        yield ('exit', None)
        yield ('done', None)

    def gen_left_hand_steps():
        side_vec = {'N': (0, -1), 'E': (1, 0), 'S': (0, 1), 'W': (-1, 0)}
        order_left = {
            'N': ['W', 'N', 'E', 'S'],
            'E': ['N', 'E', 'S', 'W'],
            'S': ['E', 'S', 'W', 'N'],
            'W': ['S', 'W', 'N', 'E'],
        }
        opposite = {'N': 'S', 'S': 'N', 'E': 'W', 'W': 'E'}
        side_to_heading = {'top': 'S', 'bottom': 'N', 'left': 'E', 'right': 'W'}
        heading = side_to_heading[m.entry_side]

        x, y = m.start_cell
        yield ('enter', (x, y))

        path_stack = [(x, y)]  # current route; top is current cell

        while True:
            if (x, y) == m.end_cell:
                yield ('exit', None)
                yield ('done', None)
                return

            moved = False
            for dircode in order_left[heading]:
                dx, dy = side_vec[dircode]
                nx, ny = x + dx, y + dy
                if 0 <= nx < m.width and 0 <= ny < m.height and m._can_move(x, y, nx, ny):
                    heading = dircode
                    if len(path_stack) >= 2 and (nx, ny) == path_stack[-2]:
                        # backtrack one step
                        yield ('backtrack', (x, y))
                        path_stack.pop()
                        x, y = nx, ny
                        yield ('step', (x, y))
                    else:
                        # forward step
                        path_stack.append((nx, ny))
                        x, y = nx, ny
                        yield ('step', (x, y))
                    moved = True
                    break

            if not moved:
                # dead-end: turn around and try again
                heading = opposite[heading]

    # ----- main loop -----
    while not _terminate:
        ch=stdscr.getch()
        if ch != -1 and building:
            continue

        if ch in (ord('q'),ord('Q'), 27): break  # 27=ESC

        elif ch in (ord('?'),):
            show_help = not show_help
            maxy,maxx=stdscr.getmaxyx()
            if show_help:
                draw_help_screen(); draw_footer(maxy,maxx); stdscr.refresh(); continue
            else:
                footer_rows=needed_footer_rows(maxx); redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('c'),ord('C')):
            color_enabled=not color_enabled
            clear_hint(); reset_drift()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('o'),ord('O')):
            # clear artifacts
            auto_mode=False; solver_iter=None; last_event_tag=None
            for (tx,ty) in trail: restore_cell(tx,ty); trail=[]
            for (bx,by) in backtracked: restore_cell(bx,by); backtracked=set()
            if in_hole=='exit': restore_at(*exit_rc)
            elif in_hole=='entry': restore_at(*entry_rc)
            else: restore_cell(*player)
            clear_hint(); reset_drift()
            in_hole='entry'; entry_rc=entrance_screen_rc()
            overlay_solution = not overlay_solution
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('g'),ord('G')):
            show_pruned = not show_pruned
            for (tx,ty) in trail: restore_cell(tx,ty)
            for (bx,by) in backtracked: restore_cell(bx,by)
            if in_hole=='exit': restore_at(*exit_rc)
            elif in_hole=='entry': restore_at(*entry_rc)
            else: restore_cell(*player)
            clear_hint(); reset_drift()
            trail=[]; backtracked=set()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('u'),ord('U')):
            charset='ascii' if charset=='unicode' else 'unicode'
            if m: m.charset=charset
            clear_hint(); reset_drift()
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            redraw_from_same_maze(maxy,maxx,footer_rows)

        elif ch in (ord('r'),ord('R')):
            auto_mode=False; solver_iter=None; last_event_tag=None
            for (tx,ty) in trail: restore_cell(tx,ty); trail=[]
            for (bx,by) in backtracked: restore_cell(bx,by); backtracked=set()
            clear_hint(); reset_drift()
            steps_taken = 0
            cur_seed = (random.randrange(1<<30) if base_seed is None else cur_seed+1)
            maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
            rebuild_background(maxy,maxx,footer_rows)

        elif ch==ord('['): auto_step_ms=min(2000,auto_step_ms+20)
        elif ch==ord(']'): auto_step_ms=max(5,auto_step_ms-20)
        elif ch==ord('{'): build_delay_ms=min(2000,build_delay_ms+10)
        elif ch==ord('}'): build_delay_ms=max(0,build_delay_ms-10)
        elif ch in (ord('B'),): build_anim = not build_anim

        elif ch in (curses.KEY_UP,ord('w'),ord('W'),ord('k'),ord('K')):   try_move(0,-1)
        elif ch in (curses.KEY_DOWN,ord('s'),ord('S'),ord('j'),ord('J')): try_move(0,+1)
        elif ch in (curses.KEY_LEFT,ord('a'),ord('A'),ord('h'),ord('H')): try_move(-1,0)
        elif ch in (curses.KEY_RIGHT,ord('d'),ord('l'),ord('L')):         try_move(+1,0)

        elif ch in (curses.KEY_BACKSPACE,127,8):
            if in_hole=='exit':
                restore_at(*exit_rc); in_hole=None; player=m.end_cell; draw_player_char(*player); clear_hint(); reset_drift()
            elif trail:
                restore_cell(*player); player=trail.pop(); draw_player_char(*player); clear_hint()
                if m and getattr(m, 'dist_to_exit', None):
                    px, py = (player if in_hole is None else m.start_cell)
                    rem_history.append(m.dist_to_exit[py][px])
                    update_drift_flag()
            else:
                if in_hole is None and m and player==m.start_cell:
                    restore_cell(*player); in_hole='entry'; entry_rc=entrance_screen_rc(); draw_player_in_hole(entry_rc); clear_hint(); reset_drift()
                    steps_taken = 0

        elif ch == ord(' '):  # toggle autosolve (SPACE only)
            # Clear dynamic artifacts
            last_event_tag=None
            for (tx,ty) in trail: restore_cell(tx,ty)
            for (bx,by) in backtracked: restore_cell(bx,by)
            if in_hole is None: restore_cell(*player)
            elif in_hole=='exit': restore_at(*exit_rc)
            clear_hint(); reset_drift()

            # If pruning overlay is visible, hide it and redraw now for a clean solver view
            if show_pruned:
                show_pruned = False
                maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                redraw_from_same_maze(maxy,maxx,footer_rows)

            # If overlay was on, turn it off and redraw too
            if overlay_solution:
                overlay_solution=False
                maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
                redraw_from_same_maze(maxy,maxx,footer_rows)

            # Reset traversal state and start from the entry hole
            trail=[]; backtracked=set(); dfs_stack=[]; dfs_visited=set(); dfs_order={}
            steps_taken = 0
            in_hole='entry'; entry_rc=entrance_screen_rc(); exit_rc=exit_screen_rc(); draw_player_in_hole(entry_rc)

            auto_mode = not auto_mode
            last_auto_step=0.0; last_event_tag=None
            if auto_mode:
                solver_iter = None
                if args.solver=='astar':
                    solver_iter = gen_astar_steps()
                elif args.solver=='left':
                    solver_iter = gen_left_hand_steps()
                else:
                    solver_iter = None  # use dfs_step()

        elif ch == ord('n'):
            # One-cell hint: flash next optimal step
            if m and getattr(m, 'dist_to_exit', None) and in_hole is None:
                px, py = player
                curd = m.dist_to_exit[py][px] if m.dist_to_exit else None
                if curd is not None and curd > 0:
                    best_next = None
                    for dx, dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                        nx, ny = px+dx, py+dy
                        if 0 <= nx < m.width and 0 <= ny < m.height and m._can_move(px,py,nx,ny):
                            d = m.dist_to_exit[ny][nx]
                            if d is not None and d == curd - 1:
                                best_next = (nx, ny)
                                break
                    if best_next:
                        # clear previous hint if present
                        if hint_cell is not None:
                            hx, hy = hint_cell
                            restore_cell(hx, hy)
                        hx, hy = best_next
                        hr, hc = cell_to_screen(hx, hy)
                        if charset == 'unicode':
                            draw_char(hr, hc+1, '·', attr_overlay())
                        else:
                            draw_char(hr, hc, '.', attr_overlay())
                        hint_cell = best_next

        elif ch==curses.KEY_RESIZE:
            last_wh=(-1,-1); clear_hint(); reset_drift()

        # keep help verlay on top if shown
        if show_help:
            maxy,maxx=stdscr.getmaxyx(); draw_help_screen(); draw_footer(maxy,maxx); stdscr.refresh(); curses.napms(15); continue

        maxy,maxx=stdscr.getmaxyx(); footer_rows=needed_footer_rows(maxx)
        if (maxy,maxx)!=last_wh or m is None:
            rebuild_background(maxy,maxx,footer_rows); last_wh=(maxy,maxx)

        # autosolve step
        if auto_mode and m:
            now=time.time()*1000.0
            if last_auto_step==0.0 or (now-last_auto_step)>=auto_step_ms:
                if args.solver=='dfs':
                    _ = dfs_step()
                else:
                    try:
                        tag,payload = next(solver_iter)
                        if tag=='visit':
                            x,y=payload; draw_visit_char(x,y); last_event_tag='visit'
                        elif tag=='enter':
                            restore_at(*entry_rc); in_hole=None
                            x,y=payload
                            player=(x,y); draw_player_char(x,y)
                            last_event_tag='enter'
                        elif tag in ('path','step'):
                            nx, ny = payload
                            if in_hole is None:
                                ox, oy = player
                                if last_event_tag != 'backtrack':
                                    restore_cell(ox, oy)
                                    draw_trail_char(ox, oy)
                                    if (ox, oy) not in trail:
                                        trail.append((ox, oy))
                            player = (nx, ny)
                            draw_player_char(nx, ny)
                            last_event_tag='step'
                        elif tag=='backtrack':
                            bx, by = payload
                            restore_cell(bx, by)
                            draw_backtrack_char(bx, by)
                            if (bx, by) in trail:
                                trail.remove((bx, by))
                            last_event_tag='backtrack'
                        elif tag=='exit':
                            in_hole='exit'; draw_player_in_hole(exit_rc); last_event_tag='exit'
                        elif tag=='done':
                            auto_mode=False; last_event_tag='done'
                    except StopIteration:
                        auto_mode=False; last_event_tag='done'
                last_auto_step=now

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

    # Non-interactive print mode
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

