#!/usr/bin/env python3
import sys
import random
import shutil
import signal
import time
from collections import deque

# Platform-specific imports for instant keypress
_ON_WINDOWS = (sys.platform.startswith('win'))
if _ON_WINDOWS:
    import msvcrt
else:
    import termios
    import tty
    import select

# ------------------ Global flags ------------------
_resize_flag = False
_terminate_flag = False

def _on_resize(signum, frame):
    global _resize_flag
    _resize_flag = True

def _on_term(signum, frame):
    # Handle SIGINT/SIGTERM gracefully (no traceback)
    global _terminate_flag, _resize_flag
    _terminate_flag = True
    _resize_flag = True  # nudge any waiting loop

# ------------------ Maze Generator ------------------

class Maze:
    def __init__(self, width, height, seed=None, show_solution=False, charset='ascii', path_char=None):
        self.width = int(max(1, width))
        self.height = int(max(1, height))
        self.charset = charset  # 'ascii' or 'unicode'
        if seed is not None:
            random.seed(seed)

        # Store only top and left walls per cell
        self.top_walls  = [[True] * self.width for _ in range(self.height)]
        self.left_walls = [[True] * self.width for _ in range(self.height)]
        self.visited    = [[False] * self.width for _ in range(self.height)]

        # Generate perfect maze via DFS
        self._gen_dfs(0, 0)

        # Track outer-frame openings (not stored per cell)
        self.open_right_rows  = set()  # rows with a gap on the right frame
        self.open_bottom_cols = set()  # columns with a gap on the bottom frame

        # Entry hole on border; start cell is adjacent interior cell
        entry_side, entry_idx = self._pick_border_hole()
        self._open_hole(entry_side, entry_idx)
        self.start_cell = self._adjacent_cell_from_hole(entry_side, entry_idx)

        # Exit hole: border cell furthest from start
        end_x, end_y = self._pick_furthest_border_cell(self.start_cell)
        exit_side, exit_idx = self._hole_from_border_cell(end_x, end_y)
        self._open_hole(exit_side, exit_idx)
        self.end_cell = (end_x, end_y)

        # Optional solution path
        self.solution = set()
        if show_solution:
            self.solution = self._solve_path(self.start_cell, self.end_cell)

        # Rendering chars
        self.use_unicode = (self.charset == 'unicode')
        self.HSEG = '──' if self.use_unicode else '--'
        self.VBAR = '│'  if self.use_unicode else '|'
        self.PATH_CHAR = ('·' if self.use_unicode else '.') if path_char is None else path_char

    # -------- Generation --------
    def _gen_dfs(self, x, y):
        self.visited[y][x] = True
        dirs = [(0,-1,'top'), (0,1,'top'), (-1,0,'left'), (1,0,'left')]
        random.shuffle(dirs)
        for dx, dy, wall in dirs:
            nx, ny = x+dx, y+dy
            if 0 <= nx < self.width and 0 <= ny < self.height and not self.visited[ny][nx]:
                if wall == 'top':
                    if dy == -1: self.top_walls[y][x] = False   # up
                    else:        self.top_walls[ny][nx] = False # down
                else:  # left
                    if dx == -1: self.left_walls[y][x] = False  # left
                    else:        self.left_walls[ny][nx] = False# right
                self._gen_dfs(nx, ny)

    # -------- Border holes --------
    def _pick_border_hole(self):
        side = random.choice(['top','bottom','left','right'])
        idx = random.randrange(self.width if side in ('top','bottom') else self.height)
        return side, idx

    def _adjacent_cell_from_hole(self, side, idx):
        if side == 'top':    return (idx, 0)
        if side == 'bottom': return (idx, self.height-1)
        if side == 'left':   return (0, idx)
        return (self.width-1, idx)  # right

    def _open_hole(self, side, idx):
        if side == 'left':
            self.left_walls[idx][0] = False
        elif side == 'right':
            self.open_right_rows.add(idx)
        elif side == 'top':
            self.top_walls[0][idx] = False
        else:  # bottom
            self.open_bottom_cols.add(idx)

    def _hole_from_border_cell(self, x, y):
        if y == 0: return ('top', x)
        if y == self.height-1: return ('bottom', x)
        if x == 0: return ('left', y)
        return ('right', y)

    # -------- Movement / BFS --------
    def _can_move(self, x, y, nx, ny):
        if nx == x-1:  return not self.left_walls[y][x]      # left
        if nx == x+1:  return not self.left_walls[ny][nx]     # right
        if ny == y-1:  return not self.top_walls[y][x]        # up
        if ny == y+1:  return not self.top_walls[ny][nx]      # down
        return False

    def _pick_furthest_border_cell(self, start):
        sx, sy = start
        seen = [[False]*self.width for _ in range(self.height)]
        dist = [[None]*self.width for _ in range(self.height)]
        q = deque([(sx, sy)])
        seen[sy][sx] = True
        dist[sy][sx] = 0
        while q:
            x, y = q.popleft()
            for dx, dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                nx, ny = x+dx, y+dy
                if 0 <= nx < self.width and 0 <= ny < self.height and not seen[ny][nx]:
                    if self._can_move(x,y,nx,ny):
                        seen[ny][nx] = True
                        dist[ny][nx] = dist[y][x]+1
                        q.append((nx,ny))
        best, bestd = start, -1
        for x in range(self.width):
            for y in (0, self.height-1):
                d = dist[y][x]
                if d is not None and d > bestd:
                    best, bestd = (x,y), d
        for y in range(1, self.height-1):
            for x in (0, self.width-1):
                d = dist[y][x]
                if d is not None and d > bestd:
                    best, bestd = (x,y), d
        return best

    def _solve_path(self, start, end):
        sx, sy = start; ex, ey = end
        q = deque([(sx, sy)])
        seen = {(sx, sy)}
        parent = {}
        while q:
            x, y = q.popleft()
            if (x, y) == (ex, ey): break
            for dx, dy in [(-1,0),(1,0),(0,-1),(0,1)]:
                nx, ny = x+dx, y+dy
                if 0 <= nx < self.width and 0 <= ny < self.height:
                    if (nx, ny) not in seen and self._can_move(x,y,nx,ny):
                        seen.add((nx, ny)); parent[(nx, ny)] = (x, y); q.append((nx, ny))
        if (ex, ey) not in parent and (sx, sy) != (ex, ey): return set()
        path, cur = {(ex, ey)}, (ex, ey)
        while cur != (sx, sy):
            cur = parent[cur]; path.add(cur)
        return path

    # -------- Rendering (ASCII or Unicode) --------
    def display(self):
        # Junction mappers (Unicode uses box-drawing; ASCII uses +/-/| with end-cap rule)
        def junction_unicode(h_left, h_right, v_up, v_down):
            L, R, U, D = bool(h_left), bool(h_right), bool(v_up), bool(v_down)
            key = (L << 3) | (R << 2) | (U << 1) | D
            table = {
                0b0000: ' ',
                0b1000: '╴', 0b0100: '╶', 0b0010: '╵', 0b0001: '╷',
                0b1100: '─', 0b0011: '│',
                0b1010: '┘', 0b1001: '┐', 0b0110: '└', 0b0101: '┌',
                0b1110: '┴', 0b1101: '┬', 0b1011: '┤', 0b0111: '├',
                0b1111: '┼',
            }
            return table.get(key, '┼')

        def junction_ascii(h_left, h_right, v_up, v_down):
            h_present = h_left or h_right
            v_present = v_up or v_down
            h_ends = h_present and not (h_left and h_right)
            v_ends = v_present and not (v_up and v_down)
            if h_present and v_present:
                return '+'
            if h_present and not v_present:
                return '+' if h_ends else '-'
            if v_present and not h_present:
                return '+' if v_ends else '|'
            return ' '

        junc = junction_unicode if self.charset == 'unicode' else junction_ascii
        HSEG = '──' if self.charset == 'unicode' else '--'
        VBAR = '│'  if self.charset == 'unicode' else '|'
        PATH_CHAR = '·' if self.charset == 'unicode' else '.'

        # Horizontal separator ABOVE row y
        def horiz_line_for_row(y):
            s = ''
            for x in range(self.width):
                h_left  = (x > 0 and self.top_walls[y][x-1])
                h_right = self.top_walls[y][x]
                v_up    = (y > 0 and self.left_walls[y-1][x])
                v_down  = self.left_walls[y][x]
                s += junc(h_left, h_right, v_up, v_down)
                s += HSEG if h_right else '  '
            h_left  = self.top_walls[y][self.width - 1]
            h_right = False
            v_up    = (y > 0 and ((y-1) not in self.open_right_rows))
            v_down  = (y not in self.open_right_rows)
            s += junc(h_left, h_right, v_up, v_down)
            return s

        # Bottom border beneath last row (ONLY last row verticals + right frame)
        def bottom_line():
            y = self.height - 1
            s = ''
            for x in range(self.width):
                h_left  = (x > 0 and ((x-1) not in self.open_bottom_cols))
                h_right = (x not in self.open_bottom_cols)
                v_up    = self.left_walls[y][x]
                v_down  = False
                s += junc(h_left, h_right, v_up, v_down)
                s += HSEG if h_right else '  '
            h_left  = ((self.width - 1) not in self.open_bottom_cols)
            h_right = False
            v_up    = (y not in self.open_right_rows)
            v_down  = False
            s += junc(h_left, h_right, v_up, v_down)
            return s

        # Middle content line for row y
        def middle_line(y):
            s = VBAR if self.left_walls[y][0] else ' '
            for x in range(self.width):
                s += (PATH_CHAR + ' ' if (x, y) in self.solution else '  ')
                if x < self.width - 1:
                    s += VBAR if self.left_walls[y][x + 1] else ' '
                else:
                    s += ' ' if y in self.open_right_rows else VBAR
            return s

        # Emit
        print(horiz_line_for_row(0))
        for y in range(self.height):
            print(middle_line(y))
            if y < self.height - 1:
                print(horiz_line_for_row(y + 1))
            else:
                print(bottom_line())

# ------------------ Terminal Fit & Watch Mode ------------------

def compute_size_for_terminal(margin_cols=0, margin_rows=0, extra_rows=0, safety_cols=2, safety_rows=0):
    """
    Fit W,H to terminal:
      lines used = 2*H + 1
      cols used  = 3*W + 1
    Reserve:
      - extra_rows   (e.g., footer)
      - safety_cols  (avoid hard-wrap at max width)
      - safety_rows  (avoid bottom spill)
    """
    cols, rows = shutil.get_terminal_size(fallback=(80, 24))
    cols = max(10, cols - margin_cols - safety_cols)
    rows = max(5, rows - margin_rows - extra_rows - safety_rows)
    max_w = max(1, (cols - 1) // 3)
    max_h = max(1, (rows - 1) // 2)
    return max_w, max_h

def render_once(width, height, seed, show_solution, charset, path_char):
    maze = Maze(width, height, seed=seed, show_solution=show_solution, charset=charset, path_char=path_char)
    maze.display()
    sys.stdout.flush()

# ----- raw key input helpers -----

class _RawStdin:
    """Context manager to put stdin into raw, noncanonical mode on POSIX. No-op on Windows."""
    def __enter__(self):
        if not _ON_WINDOWS and sys.stdin.isatty():
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)  # immediate chars; still processes Ctrl-C
        else:
            self.fd = None
            self.old = None
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None and self.old is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

def _read_key_nonblocking(timeout=0.2):
    """Return a single character if pressed, else None. Works on Windows and POSIX (raw)."""
    if _ON_WINDOWS:
        end = time.time() + timeout
        while time.time() < end:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()  # wide char
                return ch
            time.sleep(0.02)
        return None
    else:
        rlist, _, _ = select.select([sys.stdin], [], [], timeout)
        if rlist:
            try:
                return sys.stdin.read(1)
            except (IOError, OSError):
                return None
        return None

def watch_loop(seed, show_solution, charset, path_char, margin_cols, margin_rows, safety_cols, safety_rows, refresh_sec=60):
    """
    Redraw on SIGWINCH or after refresh_sec.
    Press 'q' or 'Q' to quit instantly (no Enter). Ctrl-C/SIGTERM exits cleanly.
    """
    global _resize_flag, _terminate_flag
    _resize_flag = True  # force initial draw

    FOOTER_ROWS = 2  # "\n" + footer line

    # Hide cursor while watching
    sys.stdout.write("\x1b[?25l")
    sys.stdout.flush()

    # Install signal handlers
    if hasattr(signal, 'SIGWINCH'):
        signal.signal(signal.SIGWINCH, _on_resize)
    if hasattr(signal, 'SIGINT'):
        signal.signal(signal.SIGINT, _on_term)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, _on_term)

    try:
        last_draw = 0.0
        with _RawStdin():
            while True:
                if _terminate_flag:
                    break

                if _resize_flag or (time.time() - last_draw > refresh_sec):
                    _resize_flag = False
                    w, h = compute_size_for_terminal(
                        margin_cols, margin_rows,
                        extra_rows=FOOTER_ROWS,
                        safety_cols=safety_cols,
                        safety_rows=safety_rows
                    )
                    # Clear screen + move cursor home before redraw
                    sys.stdout.write("\x1b[2J\x1b[H")
                    render_once(w, h, seed, show_solution, charset, path_char)
                    print("\n[press q to quit]  (resize your terminal to regenerate)", flush=True)
                    last_draw = time.time()

                ch = _read_key_nonblocking(0.2)
                if ch and ch.lower() == 'q':
                    break
    finally:
        # Always show cursor again
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()

# ------------------ CLI ------------------

def main():
    import argparse
    parser = argparse.ArgumentParser(description='Generate a perfect maze (top/left walls only).')
    parser.add_argument('--width', type=int, default=None, help='maze width in cells (auto-fits terminal if not set)')
    parser.add_argument('--height', type=int, default=None, help='maze height in cells (auto-fits terminal if not set)')
    parser.add_argument('--seed', type=int, default=None, help='random seed for reproducibility')
    parser.add_argument('--solve', action='store_true', help='draw the solution path from entry to exit')

    group = parser.add_mutually_exclusive_group()
    group.add_argument('--unicode', action='store_true', help='use Unicode box-drawing characters')
    group.add_argument('--ascii',   action='store_true', help='force ASCII characters')
    parser.add_argument('--charset', choices=['ascii','unicode'], default=None,
                        help='explicitly choose character set (overrides --unicode/--ascii)')
    parser.add_argument('--pathchar', default=None, help='override path character')

    parser.add_argument('--margin-cols', type=int, default=0, help='subtract columns from detected terminal width')
    parser.add_argument('--margin-rows', type=int, default=0, help='subtract rows from detected terminal height')

    parser.add_argument('--watch', action='store_true', help='redraw when the terminal is resized; press q to quit')

    # Safety margins for watch mode
    parser.add_argument('--safety-cols', type=int, default=2, help='extra columns to reserve to avoid wrapping')
    parser.add_argument('--safety-rows', type=int, default=2, help='extra rows to reserve (on top of footer)')

    args = parser.parse_args()
    no_cli_args = (len(sys.argv) == 1)
    show_solution = args.solve or no_cli_args

    if args.charset:
        charset = args.charset
    elif args.unicode:
        charset = 'unicode'
    elif args.ascii:
        charset = 'ascii'
    else:
        charset = 'ascii'

    if args.width is None or args.height is None:
        extra_rows = (2 if args.watch else 0)
        width, height = compute_size_for_terminal(
            args.margin_cols, args.margin_rows,
            extra_rows=extra_rows,
            safety_cols=(args.safety_cols if args.watch else 1),
            safety_rows=(args.safety_rows if args.watch else 0)
        )
    else:
        width, height = args.width, args.height

    # Install clean exit handlers for static path too
    if hasattr(signal, 'SIGINT'):
        signal.signal(signal.SIGINT, _on_term)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, _on_term)

    try:
        if args.watch:
            watch_loop(args.seed, show_solution, charset, args.pathchar,
                       args.margin_cols, args.margin_rows,
                       args.safety_cols, args.safety_rows)
        else:
            # Clear screen + move cursor home, hide cursor during render, then restore
            sys.stdout.write("\x1b[?25l\x1b[2J\x1b[H")
            render_once(width, height, args.seed, show_solution, charset, args.pathchar)
    except KeyboardInterrupt:
        # Silently ignore Ctrl-C; cleanup runs in finally
        pass
    finally:
        # Always ensure cursor visible again
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()

if __name__ == '__main__':
    main()

