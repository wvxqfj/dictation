"""Перевод на лету с живой правкой (режим «по-английски», локальный переводчик).

Распознавание режет речь паузами, и на каждом обрывке ставит точку и заглавную букву: «Я не могу получить
полный доступ. К функциям. Разработчика на моём Watch.» Если переводить обрывки по отдельности, получается
«I can't get full access. to functions. Developer on my Watch.».

Поэтому русский текст сначала собирается в скрытом буфере — тем же LiveText, что и в русском режиме, с той же
живой правкой (она склеивает обрывки, убирает паразиты и оговорки), — а на экран идёт перевод этого буфера по
предложениям. Пока фраза говорится, её перевод дописывается к уже напечатанному; законченная фраза и каждое
предложение, изменённое правкой, переводятся заново целиком, и на экране исправляется изменившийся хвост
(если пользователь ничего не трогал в окне)."""
import difflib
import logging
import re
import threading
import time

import winapi as w
from live_edit import LiveText

log = logging.getLogger("dictation")

_SENT = re.compile(r".*?(?:[.!?…]+(?=\s|$)|$)", re.S)
_CYR_CAP = re.compile(r"^[А-ЯЁ][а-яё]")
SENTENCE_END = ".!?…"
CLAUSE_END = SENTENCE_END + ",;:—"


def split_sentences(text):
    """Предложения текста (без пробелов по краям); последнее может быть незаконченным."""
    return [m.group().strip() for m in _SENT.finditer(text.strip()) if m.group().strip()]


def lower_continuation(before, phrase):
    """Обрывок после паузы распознаватель начинает с заглавной («…модифицировать | Часы и получить»).
    Если предложение перед ним не закончено, это продолжение — первая буква строчная, иначе переводчик
    принимает слово за имя («the Clock»). Аббревиатуры и латиницу не трогаем."""
    tail = before.rstrip()
    if not tail or tail[-1] in SENTENCE_END or not _CYR_CAP.match(phrase):
        return phrase
    return phrase[0].lower() + phrase[1:]


class TranslatedText:
    """Тот же интерфейс, что у LiveText для потокового режима: stream_phrase / finish / text / screen."""

    def __init__(self, translate, cleanup, can_edit, prior=None):
        self.translate = translate      # (text, context) -> перевод; context = (исходник, его перевод)
        self.can_edit = can_edit        # можно ли стирать напечатанное на экране
        self.cond = threading.Condition()
        self.ru = ""                    # скрытый русский текст этой сессии (как его «напечатал» LiveText)
        self.shown = ""                 # что из перевода напечатано на экране
        self.version = 0                # растёт при каждом изменении ru
        self.rendered = -1
        self.closed = False
        self.frozen = False             # пользователь работал с окном: на экране только допечатываем
        self.frozen_en = ""
        self.ru_cut = 0                 # при frozen переводится только ru[ru_cut:]
        self.pending_ru = ""            # и то, что к моменту заморозки ещё не попало на экран
        self.cache = {}                 # готовое предложение (исходник) -> перевод
        self.open = ("", "")            # последнее незаконченное предложение: исходник и перевод на экране
        self.prev_words = None          # прошлый перевод недоговорённой фразы — для устоявшихся слов
        self.interim_first = None       # первое слово недоговорённого предложения — чьи это переводы
        self.interim_shown = ""         # что из него уже показано (на паузах в переводе не укорачиваем)
        self.shown_ru = ""              # русский текст, перевод которого сейчас на экране
        self.typed_any = False
        self.prior = prior              # () -> текст перед курсором; он английский, русской правке не нужен
        self.before = None
        self.live = LiveText(cleanup, lambda: not self.frozen, None, typer=self._virtual)
        self.thread = threading.Thread(target=self._sync, daemon=True, name="translate-live")
        self.thread.start()

    # --- то, что видит сессия

    @property
    def text(self):
        with self.cond:
            return self.shown

    @property
    def screen(self):
        return (self.before or "") + self.text

    def _lead(self):
        """Пробел перед переводом, если на экране перед курсором не пробел."""
        if self.before is None:
            try:
                self.before = (self.prior() if self.prior else "") or ""
            except Exception:
                log.exception("текст перед курсором")
                self.before = ""
            if self.before.strip():
                log.info("перед курсором: %r", self.before[-80:])
        last = self.before[-1:]
        return " " if last and not last.isspace() and last not in "([{«„" else ""

    def stream_phrase(self, text, done):
        with self.live.cond:
            if done and not self.live.cur:
                text = lower_continuation(self.live.frozen + self.live.tail, text)
        self.live.stream_phrase(text, done)

    def finish(self):
        self.live.finish()              # последняя правка русского и снятие точки в конце
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        self.thread.join(15)

    # --- скрытый буфер

    def _virtual(self, text, backspaces=0):
        """Вызывается LiveText под его замком — только запоминаем и будим поток перевода."""
        text = w.clean_text(text)
        with self.cond:
            self.ru = (self.ru[:len(self.ru) - backspaces] if backspaces else self.ru) + text
            self.version += 1
            self.cond.notify_all()

    # --- перевод и экран

    def _sync(self):
        while True:
            with self.cond:
                while self.version == self.rendered and not self.closed:
                    self.cond.wait()
                closing = self.closed
            with self.live.cond:            # снимок: текст и недоговорённая фраза — согласованные
                with self.cond:
                    ru, version = self.ru, self.version
                interim = bool(self.live.cur) and not closing
            try:
                target = self._render(ru, interim)
                self._show(target, ru)
            except Exception:
                log.exception("перевод")
            with self.cond:
                self.rendered = version
                if closing and self.version == version:
                    return

    def _render(self, ru, interim):
        if self.frozen:
            base, ru = self.frozen_en, (" " + self.pending_ru if self.pending_ru else "") + ru[self.ru_cut:]
        else:
            base = ""
        lead = ru[:len(ru) - len(ru.lstrip())] if self.frozen else self._lead()
        sents = split_sentences(ru)
        if not sents:
            return base
        out = []
        for i, src in enumerate(sents):
            last = i == len(sents) - 1
            if not last or (not interim and src[-1] in SENTENCE_END):
                out.append(self._sentence(src))
            else:
                out.append(self._last(src, interim))
        if not interim:
            self.prev_words, self.interim_shown, self.interim_first = None, "", None
            if sents[-1][-1] in SENTENCE_END:
                self.open = ("", "")
        en = " ".join(x for x in out if x)
        if en and en[0] in ",;:" and base:
            return base + en
        return base + (lead if en else "") + en

    def _sentence(self, src):
        """Перевод законченного предложения (из кэша или заново)."""
        if src not in self.cache:
            t0 = time.time()
            # целиком, а не продолжением уже напечатанного: так перевод заметно лучше,
            # а разницу с экраном исправит _show
            out = self.translate(src, None)
            self.cache[src] = out
            log.info("перевод (%.2fs): %s -> %s", time.time() - t0, src, out)
        return self.cache[src]

    def _continue(self, src, o_src, o_en):
        """Предложение выросло новым обрывком: начало на экране уже переведено — модель его продолжает."""
        rest = src[len(o_src):].strip()
        out = self.translate(rest, (o_src, o_en)) if rest else ""
        if not out:
            return o_en
        sep = "" if out[0] in CLAUSE_END else " "
        return o_en + sep + out

    def _last(self, src, interim):
        """Незаконченное предложение: фраза ещё говорится или кончилась без точки."""
        o_src, o_en = self.open
        if interim and o_src and o_en and src.startswith(o_src) and src != o_src:
            out = self._continue(src, o_src, o_en)   # пока говорят — дописываем к тому, что на экране
        elif src == o_src:
            out = o_en
        elif src + "." in self.cache:
            out = self.cache[src + "."].rstrip(".")   # в конце сняли точку — перевод тот же
        else:
            out = self.translate(src, None)
        if not interim:
            self.prev_words, self.interim_shown = None, ""
            if src != o_src:
                log.info("перевод: %s -> %s", src, out)
            self.open = (src, out)
            return out
        # недоговорённое: показываем только слова, совпавшие в двух переводах подряд
        first = src.split()[0]
        if self.interim_first != first:     # началось другое предложение — прошлые переводы не в счёт
            self.prev_words, self.interim_shown, self.interim_first = None, "", first
        words = out.split()
        prev, self.prev_words = self.prev_words, words
        n = 0
        while prev is not None and n < min(len(words), len(prev)) and _norm(words[n]) == _norm(prev[n]):
            n += 1
        keep = o_en if o_src and src.startswith(o_src) else ""
        shown = " ".join(words[:n])
        if n == len(words):
            shown = shown.rstrip(SENTENCE_END)
        if len(keep) > len(shown):
            shown = keep
        if self.interim_shown.startswith(shown):
            shown = self.interim_shown          # на паузе модель засомневалась — не стираем
        self.interim_shown = shown
        return shown

    def _show(self, target, ru):
        with self.cond:
            shown = self.shown
        if target == shown:
            return
        if target.startswith(shown):
            w.type_text(target[len(shown):])
        elif not self.frozen and self.can_edit():
            p = 0
            while p < min(len(shown), len(target)) and shown[p] == target[p]:
                p += 1
            w.type_text(target[p:], backspaces=len(shown) - p)
        elif self.frozen:
            # стирать нельзя — допечатываем слова, которых на экране ещё нет
            sw, tw = shown.split(), target.split()
            if len(tw) <= len(sw):
                return
            target = shown + " " + " ".join(tw[len(sw):])
            w.type_text(target[len(shown):])
        else:
            # пользователь щёлкнул или печатал: исправлять уже нельзя, дальше переводим только новое
            log.info("перевод: пользователь работает с окном — дальше только допечатываю")
            with self.live.cond:
                self.frozen = True
                self.frozen_en = shown
                self.ru_cut = len(self.ru)
                self.pending_ru = _unshown(self.shown_ru, self.ru)
                self.live._freeze_all()
                self.live.cleanup = None
            with self.cond:
                self.version += 1           # перевести заново то, что ещё не на экране
            return
        with self.cond:
            self.shown = target
            self.shown_ru = ru
        self.typed_any = self.typed_any or bool(target.strip())


def _unshown(shown_ru, ru):
    """Слова ru после тех, чей перевод уже на экране (правка могла поменять знаки и регистр)."""
    a, b = shown_ru.split(), ru.split()
    sm = difflib.SequenceMatcher(None, [_norm(x) for x in a], [_norm(x) for x in b], autojunk=False)
    blocks = [m for m in sm.get_matching_blocks() if m.size]
    end = blocks[-1].b + blocks[-1].size if blocks else 0
    return " ".join(b[end:])


def _norm(word):
    return word.strip(".,!?…:;—-«»\"'()").lower().replace("ё", "е")
