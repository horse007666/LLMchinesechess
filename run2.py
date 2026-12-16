# -*- coding: utf-8 -*-
import os
import time
import queue
import ctypes
import threading
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np
import torch
from PIL import Image, ImageGrab
from torchvision import transforms

import run

if os.name == 'nt':
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE_DIR, 'chinese_chess_model.pth')
DETECT_INTERVAL = 3.0
CROP_RATIO = 0.85
EMPTY_CONF_THRESHOLD = 0.85
BOARD_MARGIN = 34
BOARD_CELL = 52

PIECE_TEXT = {
    'R': '车', 'N': '马', 'B': '相', 'A': '士', 'K': '帅', 'C': '炮', 'P': '兵',
    'r': '车', 'n': '马', 'b': '象', 'a': '士', 'k': '将', 'c': '炮', 'p': '卒',
}

_model_ready = False
_model_lock = threading.Lock()


def ensure_model():
    global _model_ready
    if _model_ready:
        return
    with _model_lock:
        if _model_ready:
            return
        run.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        run.model = run.ChineseChessCNN()
        run.model.load_state_dict(torch.load(MODEL_PATH, map_location=run.device))
        run.model.eval()
        run.model.to(run.device)
        run.transform = transforms.Compose([
            transforms.Resize((54, 54)),
            transforms.ToTensor(),
            transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])
        ])
        _model_ready = True


def predict_piece(cell_bgr):
    ensure_model()
    rgb = cv2.cvtColor(cell_bgr, cv2.COLOR_BGR2RGB)
    tensor = run.transform(Image.fromarray(rgb)).unsqueeze(0).to(run.device)
    with torch.no_grad():
        output = run.model(tensor)
        probability = torch.softmax(output, dim=1)
        confidence, predicted = torch.max(probability, 1)
    label = predicted.item() + 1
    return label, run.fen_dict[label], float(confidence.item())


def _clamp(value, low, high):
    return max(low, min(high, value))


def has_piece_circle(cell_bgr, param2=18):
    """
    判断一个棋位内是否存在圆形棋子轮廓，用于剔除空格。
    模型未训练“空格”类别，空格会被误判为炮等棋子，必须靠圆检测过滤。
    """
    if cell_bgr.size == 0:
        return False
    gray = cv2.cvtColor(cell_bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.medianBlur(gray, 5)
    h, w = gray.shape[:2]
    min_radius = max(int(min(h, w) * 0.28), 4)
    max_radius = max(int(min(h, w) * 0.58), 6)
    circles = cv2.HoughCircles(gray, cv2.HOUGH_GRADIENT, 1, minDist=min(h, w),
                               param1=100, param2=param2,
                               minRadius=min_radius, maxRadius=max_radius)
    if circles is None:
        return False
    for cx, cy, _ in circles[0]:
        if abs(cx - w / 2.0) < 0.30 * w and abs(cy - h / 2.0) < 0.30 * h:
            return True
    return False


def recognize_board(full_bgr, left_top, right_bottom,
                    conf_threshold=EMPTY_CONF_THRESHOLD):
    """
    根据棋盘左上角棋位中心与右下角棋位中心，推算 9x10 棋位，逐格裁图推理并生成 FEN。
    返回: board(10x9), details(每格 (字符, 置信度)), fen
    """
    x1, y1 = float(left_top[0]), float(left_top[1])
    x2, y2 = float(right_bottom[0]), float(right_bottom[1])
    cell_w = (x2 - x1) / 8.0
    cell_h = (y2 - y1) / 9.0

    height, width = full_bgr.shape[:2]
    half_w = max(cell_w * CROP_RATIO / 2.0, 2.0)
    half_h = max(cell_h * CROP_RATIO / 2.0, 2.0)

    board = [[' ' for _ in range(9)] for _ in range(10)]
    details = []

    for row in range(10):
        row_detail = []
        for col in range(9):
            cx = x1 + col * cell_w
            cy = y1 + row * cell_h

            left = _clamp(int(round(cx - half_w)), 0, width - 1)
            right = _clamp(int(round(cx + half_w)), left + 1, width)
            top = _clamp(int(round(cy - half_h)), 0, height - 1)
            bottom = _clamp(int(round(cy + half_h)), top + 1, height)

            g_left = _clamp(int(round(cx - cell_w / 2.0)), 0, width - 1)
            g_right = _clamp(int(round(cx + cell_w / 2.0)), g_left + 1, width)
            g_top = _clamp(int(round(cy - cell_h / 2.0)), 0, height - 1)
            g_bottom = _clamp(int(round(cy + cell_h / 2.0)), g_top + 1, height)

            crop = full_bgr[top:bottom, left:right]
            circle_cell = full_bgr[g_top:g_bottom, g_left:g_right]

            char = ' '
            confidence = 0.0
            if crop.size > 0:
                _, char, confidence = predict_piece(crop)
            if not has_piece_circle(circle_cell) or confidence < conf_threshold:
                char = ' '
            board[row][col] = char
            row_detail.append((char, confidence))
        details.append(row_detail)

    fen = run.board_to_fen(board)
    return board, details, fen


class ChessFenApp:
    def __init__(self, root):
        self.root = root
        self.root.title("中国象棋 FEN 实时识别")
        self.root.geometry("660x780")
        self.root.minsize(620, 720)

        self.left_top = None
        self.right_bottom = None
        self.stop_event = None
        self.worker = None
        self.queue = queue.Queue(maxsize=1)
        self.overlay = None
        self.points = []
        self.poll_gen = 0

        toolbar = ttk.Frame(root, padding=8)
        toolbar.pack(fill='x')

        self.btn_locate = ttk.Button(toolbar, text="定位棋盘", command=self.locate_board)
        self.btn_locate.pack(side='left')

        self.btn_stop = ttk.Button(toolbar, text="停止检测",
                                   command=self.stop_detection, state='disabled')
        self.btn_stop.pack(side='left', padx=8)

        self.status_var = tk.StringVar(
            value="请点击“定位棋盘”，依次点选棋盘左上角棋位中心、右下角棋位中心")
        ttk.Label(toolbar, textvariable=self.status_var).pack(side='left', padx=8)

        fen_frame = ttk.LabelFrame(root, text="FEN 编码", padding=8)
        fen_frame.pack(fill='x', padx=8, pady=4)
        self.fen_var = tk.StringVar(value="")
        ttk.Label(fen_frame, textvariable=self.fen_var,
                  font=("Consolas", 12), wraplength=780).pack(anchor='w')

        board_frame = ttk.LabelFrame(root, text="棋盘识别结果（红色为红方，深色为黑方）", padding=6)
        board_frame.pack(fill='both', expand=True, padx=8, pady=4)
        self.canvas = tk.Canvas(board_frame, bg='#f5e3c3', highlightthickness=0,
                                width=2 * BOARD_MARGIN + 8 * BOARD_CELL,
                                height=2 * BOARD_MARGIN + 9 * BOARD_CELL)
        self.canvas.pack(anchor='center', expand=True)
        self._draw_board([[' ' for _ in range(9)] for _ in range(10)])

        ttk.Label(root, text="提示：请把本窗口移到棋盘区域之外；空格由圆形检测判定，置信度阈值 %.2f 可在 run2.py 顶部调整。"
                             % EMPTY_CONF_THRESHOLD).pack(anchor='w', padx=10, pady=(0, 8))

    # ---------------- 定位 ----------------
    def locate_board(self):
        if self.overlay is not None:
            return
        self.stop_detection()
        self.points = []

        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()

        overlay = tk.Toplevel(self.root)
        overlay.overrideredirect(True)
        overlay.attributes('-topmost', True)
        overlay.attributes('-alpha', 0.30)
        overlay.geometry("%dx%d+0+0" % (screen_w, screen_h))
        overlay.configure(bg='black')

        canvas = tk.Canvas(overlay, bg='black', highlightthickness=0, cursor='crosshair')
        canvas.pack(fill='both', expand=True)
        tip = canvas.create_text(screen_w // 2, 40, fill='yellow',
                                 font=("Microsoft YaHei", 18, "bold"),
                                 text="请点击棋盘左上角棋位的中心点（Esc 取消）")
        canvas.bind('<Button-1>', lambda e: self._on_overlay_click(e, overlay, canvas, tip))
        overlay.bind('<Escape>', lambda e: self._cancel_locate())

        self.overlay = overlay
        overlay.lift()
        overlay.focus_force()
        try:
            overlay.grab_set()
        except Exception:
            pass

    def _cancel_locate(self):
        if self.overlay is not None:
            try:
                self.overlay.grab_release()
            except Exception:
                pass
            self.overlay.destroy()
            self.overlay = None
        self.points = []
        self.status_var.set("已取消定位，可重新点击“定位棋盘”")

    def _on_overlay_click(self, event, overlay, canvas, tip):
        x, y = event.x_root, event.y_root
        self.points.append((x, y))

        if len(self.points) == 1:
            canvas.create_line(x - 15, y, x + 15, y, fill='lime', width=2)
            canvas.create_line(x, y - 15, x, y + 15, fill='lime', width=2)
            canvas.itemconfigure(tip, text="请点击棋盘右下角棋位的中心点（Esc 取消）")
            return

        try:
            overlay.grab_release()
        except Exception:
            pass
        overlay.destroy()
        self.overlay = None

        (ax, ay), (bx, by) = self.points
        x1, x2 = min(ax, bx), max(ax, bx)
        y1, y2 = min(ay, by), max(ay, by)
        self.points = []

        if x2 - x1 < 40 or y2 - y1 < 40:
            self.status_var.set("两点距离过近，请重新定位")
            return

        self.left_top = (x1, y1)
        self.right_bottom = (x2, y2)
        self.status_var.set("定位完成：%s -> %s，开始检测" % (self.left_top, self.right_bottom))
        self.start_detection()

    # ---------------- 检测 ----------------
    def start_detection(self):
        if self.left_top is None:
            return
        self.stop_detection()
        self.stop_event = threading.Event()
        self.worker = threading.Thread(
            target=self._worker_loop,
            args=(self.left_top, self.right_bottom, self.stop_event),
            daemon=True
        )
        self.worker.start()

        self.btn_stop.config(state='normal')
        self.status_var.set("检测中（每 %.0f 秒刷新一次）..." % DETECT_INTERVAL)
        self.poll_gen += 1
        self._poll(self.poll_gen)

    def stop_detection(self):
        if self.stop_event is not None:
            self.stop_event.set()
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(timeout=2.0)
        self.worker = None
        self.stop_event = None
        self.poll_gen += 1
        self.btn_stop.config(state='disabled')
        if self.left_top is not None:
            self.status_var.set("已停止检测，可重新“定位棋盘”后再开始")

    def _put(self, item):
        while True:
            try:
                self.queue.put_nowait(item)
                return
            except queue.Full:
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    return

    def _worker_loop(self, left_top, right_bottom, stop_event):
        try:
            ensure_model()
        except Exception as exc:
            self._put(('err', '模型加载失败: %s' % exc))
            return

        while not stop_event.is_set():
            start = time.time()
            try:
                shot = np.array(ImageGrab.grab())
                bgr = cv2.cvtColor(shot[:, :, :3], cv2.COLOR_RGB2BGR)
                board, details, fen = recognize_board(bgr, left_top, right_bottom)
                self._put(('ok', (fen, board, details, time.time() - start)))
            except Exception as exc:
                self._put(('err', str(exc)))

            remain = DETECT_INTERVAL - (time.time() - start)
            if remain > 0:
                stop_event.wait(remain)

    def _poll(self, gen):
        if gen != self.poll_gen or self.stop_event is None or self.stop_event.is_set():
            return
        try:
            item = self.queue.get_nowait()
        except queue.Empty:
            item = None

        if item is not None:
            kind, payload = item
            if kind == 'ok':
                fen, board, details, cost = payload
                self.fen_var.set(fen)
                self._render_board(board, details)
                count = sum(1 for row in details for ch, _ in row if ch != ' ')
                self.status_var.set("检测中（每 %.0f 秒刷新一次）：棋子 %d 个，最近耗时 %.2fs"
                                    % (DETECT_INTERVAL, count, cost))
            else:
                self.status_var.set("识别出错: %s" % payload)

        self.root.after(150, lambda: self._poll(gen))

    def _render_board(self, board, details):
        self._draw_board(board)

    def _draw_board(self, board):
        canvas = self.canvas
        canvas.delete('all')

        margin, cell = BOARD_MARGIN, BOARD_CELL
        x0, y0 = margin, margin
        x1, y1 = margin + 8 * cell, margin + 9 * cell
        line_color = '#6b4a2b'

        canvas.create_rectangle(x0, y0, x1, y1, fill='#f3ddb3', outline='')

        for row in range(10):
            y = y0 + row * cell
            canvas.create_line(x0, y, x1, y, fill=line_color, width=1.2)

        for col in range(9):
            x = x0 + col * cell
            if col in (0, 8):
                canvas.create_line(x, y0, x, y1, fill=line_color, width=1.2)
            else:
                canvas.create_line(x, y0, x, y0 + 4 * cell, fill=line_color, width=1.2)
                canvas.create_line(x, y0 + 5 * cell, x, y1, fill=line_color, width=1.2)

        for cx1, cy1, cx2, cy2 in ((3, 0, 5, 2), (5, 0, 3, 2),
                                   (3, 7, 5, 9), (5, 7, 3, 9)):
            canvas.create_line(x0 + cx1 * cell, y0 + cy1 * cell,
                               x0 + cx2 * cell, y0 + cy2 * cell,
                               fill=line_color, width=1.2)

        canvas.create_rectangle(x0 - 3, y0 - 3, x1 + 3, y1 + 3,
                                outline='#6b4a2b', width=2)
        canvas.create_text(x0 + 2 * cell, y0 + 4.5 * cell, text="楚 河",
                           fill='#8a6a45', font=("Microsoft YaHei", 15, "bold"))
        canvas.create_text(x0 + 6 * cell, y0 + 4.5 * cell, text="汉 界",
                           fill='#8a6a45', font=("Microsoft YaHei", 15, "bold"))

        for row in range(10):
            for col in range(9):
                ch = board[row][col]
                if ch == ' ':
                    continue
                self._draw_piece(canvas, x0 + col * cell, y0 + row * cell, ch, cell)

    @staticmethod
    def _draw_piece(canvas, cx, cy, ch, cell):
        color = '#b03a2e' if ch.isupper() else '#1f1f1f'
        radius = cell * 0.42
        canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                           fill='#f2dfb6', outline=color, width=2)
        inner = radius - 4
        canvas.create_oval(cx - inner, cy - inner, cx + inner, cy + inner,
                           outline=color, width=1)
        canvas.create_text(cx, cy, text=PIECE_TEXT.get(ch, ch), fill=color,
                           font=("Microsoft YaHei", int(cell * 0.40), "bold"))


def main():
    root = tk.Tk()
    ChessFenApp(root)
    root.mainloop()


if __name__ == '__main__':
    main()