# Teams Chat: módulo de aplicación para el nuevo Microsoft Teams (ms-teams.exe).
# Solo se carga cuando Teams está activo, así que no afecta al resto de NVDA.
# Copyright (C) 2026 Julio Villa. Distribuido bajo la GNU GPL versión 2 (ver LICENSE).

import os
import re
import time
from collections import deque, namedtuple
from functools import partial

import api
import appModuleHandler
import config
import gui
import ui
import wx
from controlTypes import Role, State
from gui import guiHelper
from keyboardHandler import KeyboardInputGesture
from logHandler import log

# Mantener igual que en globalPlugins/teamsChat.py.
CONF_SECTION = "teamsChat"
config.conf.spec[CONF_SECTION] = {
	"numpadGestures": "boolean(default=True)",
	"attachmentAction": "option('viewer', 'browser', 'download', default='browser')",
}

# Identificadores del DOM de Teams, obtenidos explorando la interfaz real.
CHAT_LIST_ID = "chat-pane-list"
# Contenedor común de la lista de mensajes y del cuadro de redacción.
MESSAGE_PANE_ID = "message-pane-layout-a11y"
BODY_ID_PREFIX = "message-body-"
AUTHOR_ID_PREFIX = "author-"
CONTENT_ID_PREFIX = "content-"
ATTACHMENTS_ID_PREFIX = "attachments-"
MY_BODY_CLASS = "fui-ChatMyMessage__body"

# Límites para no recorrer árboles enormes si Teams cambia su estructura.
MAX_ANCESTOR_DEPTH = 60
# Cada nodo cuesta ~0,7 ms, pero recién cambiado el chat puede costar mucho más
# (se vio un recorrido de 3,5 s): por eso además hay un límite de tiempo.
MAX_FALLBACK_NODES = 1500
MAX_PANE_NODES = 1500
MAX_SEARCH_SECONDS = 1.0
# Niveles a subir desde la lista hasta el panel de mensajes.
MAX_PANE_DEPTH = 15
MAX_TEXT_DEPTH = 15
MAX_MY_NAME_SCAN = 30
MAX_DUMP_NODES = 400

# Segundos entre pulsaciones para contar como doble pulsación.
REPEAT_WINDOW = 0.5

# Esperas al manejar menús de Teams (milisegundos).
FOCUS_DELAY_MS = 150
MENU_POLL_MS = 100
MENU_POLL_ATTEMPTS = 20
FOCUS_POLL_ATTEMPTS = 10
# Texto de la opción del menú contextual de un adjunto (Teams en español).
DOWNLOAD_ITEM_NAME = "Descargar"

SCRIPT_CATEGORY = "Teams Chat"
NO_CHAT_LIST_MESSAGE = "No se encontró la lista de mensajes. Abre un chat."


def _attrs(obj):
	try:
		return obj.IA2Attributes or {}
	except Exception:
		return {}


def _domId(obj):
	return _attrs(obj).get("id", "")


def _children(obj):
	try:
		return obj.children
	except Exception:
		return []


def _role(obj):
	try:
		return obj.role
	except Exception:
		return None


def _name(obj):
	try:
		return obj.name or ""
	except Exception:
		return ""


def _findDescendant(obj, predicate, maxDepth):
	"""Busca en profundidad el primer descendiente que cumpla predicate."""
	stack = [(child, 1) for child in reversed(_children(obj))]
	while stack:
		node, depth = stack.pop()
		if predicate(node):
			return node
		if depth < maxDepth:
			stack.extend((child, depth + 1) for child in reversed(_children(node)))
	return None


def _findById(root, domId, maxNodes, maxSeconds=MAX_SEARCH_SECONDS):
	"""Búsqueda en anchura de un id, con un límite de nodos visitados y de tiempo."""
	queue = deque([root])
	visited = 0
	deadline = time.perf_counter() + maxSeconds
	while queue and visited < maxNodes:
		if time.perf_counter() > deadline:
			log.debug(f"teamsChat: búsqueda de {domId} cortada por tiempo tras {visited} nodos")
			return None
		node = queue.popleft()
		visited += 1
		if _domId(node) == domId:
			return node
		queue.extend(_children(node))
	return None


def _paneAncestor(chatList):
	"""Panel de mensajes que contiene la lista, o None."""
	obj = chatList
	for _ in range(MAX_PANE_DEPTH):
		try:
			obj = obj.parent
		except Exception:
			return None
		if obj is None:
			return None
		if _domId(obj) == MESSAGE_PANE_ID:
			return obj
	return None


def _isImage(obj):
	"""Imagen enviada en el mensaje. Se distingue de los emojis por su
	dirección blob: (las imágenes subidas por los usuarios la tienen)."""
	if _role(obj) != Role.GRAPHIC:
		return False
	attrs = _attrs(obj)
	return attrs.get("tag") == "img" and attrs.get("src", "").startswith("blob:")


def _collectText(obj, depth=0, images=None):
	"""Junta el texto visible de un objeto: los nombres de sus hojas.
	Si se pasa images, las imágenes se apartan ahí en vez de leer su nombre."""
	if images is not None and _isImage(obj):
		images.append(obj)
		return []
	kids = _children(obj)
	if not kids or depth >= MAX_TEXT_DEPTH:
		try:
			name = obj.name
		except Exception:
			name = None
		return [name] if name else []
	parts = []
	for kid in kids:
		parts.extend(_collectText(kid, depth + 1, images))
	return parts


def _cleanText(parts):
	return re.sub(r"\s+", " ", " ".join(parts)).strip()


URL_RE = re.compile(r"https?://\S+")

# obj es el elemento del adjunto en Teams (para abrirlo en el visor).
Attachment = namedtuple("Attachment", "name url obj")


class ChatMessage:
	def __init__(
		self, container, body, author, text, isMine,
		quoteAuthor=None, quoteText=None, links=(), attachments=(), images=(),
	):
		self.container = container
		self.body = body
		self.author = author
		self.text = text
		self.isMine = isMine
		self.quoteAuthor = quoteAuthor
		self.quoteText = quoteText
		# Listas de (texto o nombre de archivo, dirección).
		self.links = list(links)
		self.attachments = list(attachments)
		# Objetos de las imágenes del mensaje (para abrirlas en el visor).
		self.images = list(images)

	def speechText(self, myName):
		author = "Tú" if self.isMine else (self.author or "Desconocido")
		parts = [self.text] if self.text else []
		if self.images:
			parts.append("Imagen" if len(self.images) == 1 else f"{len(self.images)} imágenes")
		if self.attachments:
			names = ", ".join(att.name for att in self.attachments)
			label = "Adjunto" if len(self.attachments) == 1 else f"{len(self.attachments)} adjuntos"
			parts.append(f"{label}: {names}")
		body = '. '.join(parts) or 'mensaje sin texto'
		if self.quoteText is None:
			return f"{author}: {body}"
		# "Respondiendo a ti, Ana, de acuerdo, Mensaje citado: …"
		speech = f"{author}, {body}, Mensaje citado: {self.quoteText}"
		if myName and self.quoteAuthor == myName:
			speech = f"Respondiendo a ti, {speech}"
		elif self.quoteAuthor:
			speech = f"Respondiendo a {self.quoteAuthor}, {speech}"
		return speech


def _isQuote(obj):
	"""Una cita es un grupo cuyo primer hijo es el autor citado y el último el texto citado."""
	if _role(obj) != Role.GROUPING:
		return False
	kids = _children(obj)
	return len(kids) >= 3 and _role(kids[0]) == Role.STATICTEXT and _role(kids[-1]) != Role.STATICTEXT


def _parseMessage(container, body):
	msgId = _domId(body)[len(BODY_ID_PREFIX):]
	isMine = MY_BODY_CLASS in _attrs(body).get("class", "")
	authorObj = _findDescendant(container, lambda o: _domId(o) == AUTHOR_ID_PREFIX + msgId, 4)
	author = _cleanText(_collectText(authorObj)) if authorObj else ""
	content = _findDescendant(body, lambda o: _domId(o) == CONTENT_ID_PREFIX + msgId, 2)
	quoteAuthor = quoteText = None
	textParts = []
	images = []
	if content:
		for part in _children(content):
			if quoteText is None and _isQuote(part):
				quoteKids = _children(part)
				quoteAuthor = _cleanText(_collectText(quoteKids[0]))
				quoteText = _cleanText(_collectText(quoteKids[-1]))
			else:
				textParts.extend(_collectText(part, images=images))
	return ChatMessage(
		container, body, author, _cleanText(textParts), isMine, quoteAuthor, quoteText,
		_parseLinks(content) if content else [],
		_parseAttachments(body, msgId),
		images,
	)


def _parseLinks(content):
	"""Enlaces dentro del texto del mensaje; su valor es la dirección."""
	links = []
	stack = [(child, 1) for child in reversed(_children(content))]
	while stack:
		node, depth = stack.pop()
		if _role(node) == Role.LINK:
			try:
				url = node.value
			except Exception:
				url = None
			if url:
				links.append((_cleanText(_collectText(node)) or url, url))
			continue
		if depth < MAX_TEXT_DEPTH:
			stack.extend((child, depth + 1) for child in reversed(_children(node)))
	return links


def _parseAttachments(body, msgId):
	"""Archivos adjuntos: cada uno es un grupo cuyo nombre es el nombre del archivo.
	La dirección aparece dentro, en el nombre de una sección "<archivo> <dirección>".
	"""
	box = next((c for c in _children(body) if _domId(c) == ATTACHMENTS_ID_PREFIX + msgId), None)
	if box is None:
		return []
	attachments = []
	for item in _children(box):
		name = _name(item)
		if not name:
			continue
		withUrl = _findDescendant(item, lambda o: bool(URL_RE.search(_name(o))), 6)
		match = URL_RE.search(_name(withUrl)) if withUrl else None
		attachments.append(Attachment(name, match.group(0) if match else None, item))
	return attachments


def _openUrl(url):
	# Solo direcciones web: nunca ejecutar otra cosa que venga del chat.
	if not URL_RE.match(url or ""):
		ui.message("Dirección no válida")
		return
	os.startfile(url)


def _sendKey(name):
	"""Envía una tecla directamente a Teams, sin pasar por los atajos de NVDA."""
	KeyboardInputGesture.fromName(name).send()


def _pressEnterOn(target, onCancel=None):
	"""Pulsa Intro solo si el foco sigue en target: si el usuario cambió de
	ventana mientras esperábamos, Intro acabaría en otra aplicación."""
	if api.getFocusObject() != target:
		log.debug(f"teamsChat: el foco ya no está en {_name(target)!r}; no se pulsa Intro")
		ui.message("Acción cancelada: el foco cambió")
		if onCancel:
			onCancel()
		return
	_sendKey("enter")


def _callLater(ms, func, *args):
	"""wx.CallLater que registra los errores y avisa: los pasos diferidos
	ya no están dentro del try de _runAction."""
	def run():
		try:
			func(*args)
		except Exception:
			log.error(f"teamsChat: falló el paso {func.__name__}", exc_info=True)
			ui.message("No se pudo completar la acción")
	wx.CallLater(ms, run)


class MessageActionsDialog(wx.Dialog):
	def __init__(self, parent, summary, labels):
		super().__init__(parent, title="Acciones del mensaje")
		mainSizer = wx.BoxSizer(wx.VERTICAL)
		helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
		self.actionsList = helper.addLabeledControl(summary, wx.ListBox, choices=labels)
		self.actionsList.SetSelection(0)
		self.actionsList.Bind(wx.EVT_LISTBOX_DCLICK, lambda evt: self.EndModal(wx.ID_OK))
		helper.addDialogDismissButtons(self.CreateButtonSizer(wx.OK | wx.CANCEL))
		mainSizer.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL)
		self.SetSizer(mainSizer)
		mainSizer.Fit(self)
		self.actionsList.SetFocus()
		self.CentreOnScreen()


def _messageBody(child):
	"""Cuerpo del mensaje de un hijo de la lista, o None si es un encabezado o separador."""
	if _role(child) == Role.HEADING:
		return None
	return _findDescendant(child, lambda o: _domId(o).startswith(BODY_ID_PREFIX), 3)


def _iterMessages(chatList):
	"""Recorre los mensajes de abajo hacia arriba, saltando encabezados y separadores."""
	child = chatList.lastChild
	while child:
		body = _messageBody(child)
		if body:
			yield child, body
		child = child.previous


def _neighbourMessage(container, older):
	"""(contenedor, cuerpo) del mensaje más antiguo (older) o más reciente junto a container."""
	child = container.previous if older else container.next
	while child:
		body = _messageBody(child)
		if body:
			return child, body
		child = child.previous if older else child.next
	return None


def _dumpTree(root):
	"""Líneas con rol, nombre, valor, estados y atributos de cada nodo bajo root."""
	lines = []
	stack = [(root, 0)]
	while stack and len(lines) < MAX_DUMP_NODES:
		node, depth = stack.pop()
		role = _role(node)
		try:
			value = node.value
		except Exception:
			value = None
		try:
			description = node.description
		except Exception:
			description = None
		try:
			states = sorted(s.name for s in node.states)
		except Exception:
			states = []
		try:
			actions = [node.getActionName(i) for i in range(node.actionCount)]
		except Exception:
			actions = []
		lines.append(
			f"{'  ' * depth}{role.name if role else None} name={_name(node)!r} value={value!r} "
			f"description={description!r} states={states} actions={actions} attrs={dict(_attrs(node))!r}"
		)
		if depth < MAX_TEXT_DEPTH:
			stack.extend((child, depth + 1) for child in reversed(_children(node)))
	return lines


class AppModule(appModuleHandler.AppModule):

	__gestures = {
		**{f"kb:alt+{i}": f"readMessage{i}" for i in range(10)},
		**{f"kb:alt+numLockNumpad{i}": f"readMessage{i}" for i in range(10)},
		**{f"kb:NVDA+alt+{i}": f"messageActions{i}" for i in range(10)},
		**{f"kb:NVDA+alt+numLockNumpad{i}": f"messageActions{i}" for i in range(10)},
		"kb:NVDA+alt+e": "focusComposeBox",
		"kb:alt+upArrow": "olderMessage",
		"kb:alt+downArrow": "newerMessage",
		"kb:NVDA+alt+enter": "cursorActions",
		"kb:NVDA+alt+numpadEnter": "cursorActions",
		"kb:NVDA+alt+space": "cursorActions",
		"kb:NVDA+alt+shift+d": "dumpMessage",
	}

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._myName = None
		# Última lista encontrada y el título del documento en ese momento.
		# Al cambiar de chat cambia el título y se vuelve a buscar.
		self._cachedChatList = None
		self._cachedDocName = None
		# Panel de mensajes de esa lista: parece sobrevivir al cambio de chat,
		# y buscar dentro de él es mucho más rápido que recorrer el documento.
		self._cachedPane = None
		# Última pulsación: (índice, momento en que terminó, nº de pulsaciones, mensaje).
		self._lastPress = None
		# Abrimos un menú y el usuario cambió de ventana antes de usarlo:
		# los menús de Teams no se cierran solos, así que lo cerramos al volver.
		self._closeMenuOnReturn = False
		# Cursor de mensajes: (título del documento, id del cuerpo, contenedor)
		# del último mensaje leído. Alt+flechas se mueven desde él.
		self._cursor = None

	def event_appModule_gainFocus(self):
		if self._closeMenuOnReturn:
			self._closeMenuOnReturn = False
			_callLater(FOCUS_DELAY_MS, self._closeLeftoverMenu)

	def _closeLeftoverMenu(self):
		focus = api.getFocusObject()
		if _role(focus) == Role.MENUITEM and focus.appModule is self:
			log.debug("teamsChat: cerrando el menú que quedó abierto")
			_sendKey("escape")

	def getScript(self, gesture):
		script = super().getScript(gesture)
		if (
			script is not None
			and getattr(script, "teamsChatScript", False)
			and getattr(gesture, "mainKeyName", "").startswith("numLockNumpad")
			and not config.conf[CONF_SECTION]["numpadGestures"]
		):
			# Teclado numérico desactivado: la tecla sigue su camino normal (códigos Alt).
			return None
		return script

	def _currentDocName(self):
		"""Título del documento de Teams (cambia al cambiar de chat)."""
		obj = api.getFocusObject()
		for _ in range(MAX_ANCESTOR_DEPTH):
			if obj is None:
				return None
			if _role(obj) == Role.DOCUMENT:
				return _name(obj) or None
			obj = obj.parent
		return None

	def _findChatList(self):
		"""Devuelve (lista, método usado) o (None, None)."""
		start = time.perf_counter()
		chatList, method = self._findChatListUntimed()
		elapsed = (time.perf_counter() - start) * 1000
		# Lo normal (ancestro, caché) es rápido: solo anotamos las búsquedas largas.
		if method not in ("ancestro", "caché") or elapsed > 300:
			log.debug(f"teamsChat: buscar lista {elapsed:.0f} ms ({method or 'no encontrada'})")
		return chatList, method

	def _findChatListUntimed(self):
		pane = None
		docName = None
		for start in (api.getFocusObject(), api.getNavigatorObject()):
			obj = start
			for _ in range(MAX_ANCESTOR_DEPTH):
				if obj is None:
					break
				domId = _domId(obj)
				if domId == CHAT_LIST_ID:
					return self._remember(obj), "ancestro"
				if domId == MESSAGE_PANE_ID and pane is None:
					pane = obj
				# De paso, el título del documento para validar la caché.
				if docName is None and _role(obj) == Role.DOCUMENT:
					docName = _name(obj) or None
				obj = obj.parent
		cached = self._cachedChatList
		if cached is not None and docName and docName == self._cachedDocName and _domId(cached) == CHAT_LIST_ID:
			return cached, "caché"
		if pane is not None:
			found = _findById(pane, CHAT_LIST_ID, MAX_PANE_NODES)
			if found:
				return self._remember(found, docName), "panel"
		# Foco fuera del panel (por ejemplo, en la lista de chats justo después
		# de cambiar de chat): probar el panel de la última vez.
		cachedPane = self._cachedPane
		if cachedPane is not None and cachedPane is not pane and _domId(cachedPane) == MESSAGE_PANE_ID:
			found = _findById(cachedPane, CHAT_LIST_ID, MAX_PANE_NODES)
			if found:
				return self._remember(found, docName), "panel guardado"
		found = self._findChatListInBuffer()
		if found:
			return self._remember(found, docName), "búfer"
		found = self._findChatListByWalking()
		if found:
			return self._remember(found, docName), "recorrido"
		return None, None

	def _remember(self, chatList, docName=None):
		if chatList is not self._cachedChatList:
			self._cachedPane = _paneAncestor(chatList) or self._cachedPane
		self._cachedChatList = chatList
		self._cachedDocName = docName if docName is not None else self._currentDocName()
		return chatList

	def _findChatListInBuffer(self):
		"""Búsqueda rápida en el búfer de modo exploración de NVDA."""
		ti = getattr(api.getFocusObject(), "treeInterceptor", None)
		if ti is None or not hasattr(ti, "_iterNodesByAttribs"):
			log.debug("teamsChat: sin búfer de exploración")
			return None
		try:
			for item in ti._iterNodesByAttribs({"IAccessible2::attribute_id": [CHAT_LIST_ID]}):
				obj = item.obj
				if obj is not None and _domId(obj) == CHAT_LIST_ID:
					return obj
		except Exception:
			# _iterNodesByAttribs es interno de NVDA: si cambia, seguimos con el recorrido.
			log.debugWarning("teamsChat: búsqueda en el búfer fallida", exc_info=True)
			return None
		log.debug(f"teamsChat: la lista no está en el búfer (listo: {getattr(ti, 'isReady', '?')})")
		return None

	def _findChatListByWalking(self):
		"""Último recurso: recorrer el documento con un límite de nodos."""
		doc = api.getFocusObject()
		for _ in range(MAX_ANCESTOR_DEPTH):
			if doc is None or _role(doc) == Role.DOCUMENT:
				break
			doc = doc.parent
		if doc is None:
			return None
		# El panel está por encima de la lista, así que la búsqueda en anchura
		# lo encuentra antes; desde él, la lista queda a pocos niveles.
		pane = _findById(doc, MESSAGE_PANE_ID, MAX_FALLBACK_NODES)
		if pane is not None:
			self._cachedPane = pane
			return _findById(pane, CHAT_LIST_ID, MAX_PANE_NODES)
		return _findById(doc, CHAT_LIST_ID, MAX_FALLBACK_NODES)

	def _getMessage(self, chatList, index):
		count = 0
		for container, body in _iterMessages(chatList):
			if count == index:
				return _parseMessage(container, body), count
			count += 1
		return None, count

	def _getMyName(self, chatList):
		if self._myName:
			return self._myName
		for scanned, (container, body) in enumerate(_iterMessages(chatList)):
			if scanned >= MAX_MY_NAME_SCAN:
				break
			if MY_BODY_CLASS in _attrs(body).get("class", ""):
				msg = _parseMessage(container, body)
				if msg.author:
					self._myName = msg.author
					break
		return self._myName

	def _locateMessage(self, index):
		"""Devuelve el mensaje pedido o None tras avisar al usuario."""
		start = time.perf_counter()
		chatList, method = self._findChatList()
		found = time.perf_counter()
		if chatList is None:
			log.debug(f"teamsChat: lista no encontrada en {(found - start) * 1000:.0f} ms")
			ui.message(NO_CHAT_LIST_MESSAGE)
			return None, None
		msg, count = self._getMessage(chatList, index)
		log.debug(
			f"teamsChat: mensaje {index}, buscar lista {(found - start) * 1000:.0f} ms ({method}), "
			f"leer mensaje {(time.perf_counter() - found) * 1000:.0f} ms"
		)
		if msg is None:
			ui.message(f"Solo hay {count} mensajes cargados" if count else "No hay mensajes cargados")
		else:
			self._setCursor(msg)
		return msg, chatList

	def _setCursor(self, msg):
		self._cursor = (self._currentDocName(), _domId(msg.body), msg.container)

	def _cursorMessage(self, chatList):
		"""(contenedor, cuerpo) del mensaje del cursor, o None si no hay cursor
		en este chat o el mensaje ya no está cargado."""
		if self._cursor is None:
			return None
		docName, bodyId, container = self._cursor
		if docName != self._currentDocName():
			# Otro chat: el cursor empieza de nuevo.
			self._cursor = None
			return None
		body = _messageBody(container)
		if body is not None and _domId(body) == bodyId and container.parent == chatList:
			return container, body
		# Teams volvió a dibujar la lista: buscar el mismo mensaje por su id.
		for container, body in _iterMessages(chatList):
			if _domId(body) == bodyId:
				return container, body
		log.debug("teamsChat: el mensaje del cursor ya no está cargado")
		return None

	def _moveCursor(self, gesture, older):
		chatList, _method = self._findChatList()
		if chatList is None:
			# Fuera de un chat, la tecla hace lo de siempre en Teams.
			gesture.send()
			return
		hadCursor = self._cursor is not None and self._cursor[0] == self._currentDocName()
		current = self._cursorMessage(chatList)
		if current is None:
			# Sin cursor en este chat: se empieza por el último mensaje.
			target = next(_iterMessages(chatList), None)
			if target is None:
				ui.message("No hay mensajes cargados")
				return
			if hadCursor:
				ui.message("El mensaje en el que estabas ya no está cargado. Vuelvo al último.")
		else:
			target = _neighbourMessage(current[0], older)
			if target is None:
				if older:
					self._loadOlderMessages(chatList)
				else:
					ui.message("Último mensaje")
				return
		msg = _parseMessage(*target)
		self._setCursor(msg)
		self._speakMessage(msg, chatList)

	def _loadOlderMessages(self, chatList):
		"""Teams solo carga los mensajes recientes y trae los anteriores al
		desplazar la lista hacia arriba: mostramos el principio de la lista."""
		try:
			chatList.firstChild.scrollIntoView()
		except Exception:
			log.debugWarning("teamsChat: no se pudo desplazar la lista", exc_info=True)
		ui.message("Principio de los mensajes cargados. Pulsa de nuevo para seguir si Teams carga más.")

	def _speakMessage(self, msg, chatList):
		if msg.isMine:
			self._myName = msg.author or self._myName
		myName = self._getMyName(chatList) if msg.quoteText is not None else self._myName
		ui.message(msg.speechText(myName))

	def _readMessage(self, index):
		# Contamos las pulsaciones nosotros, desde que terminó la anterior:
		# el contador de NVDA mide desde que empezó, y si la lectura tarda
		# la segunda pulsación ya no cuenta como repetición.
		last = self._lastPress
		isRepeat = (
			last is not None
			and last[0] == index
			and time.perf_counter() - last[1] < REPEAT_WINDOW
		)
		presses = last[2] + 1 if isRepeat else 1
		if presses == 2 and last[3] is not None:
			msg = last[3]
			# Sin texto (solo adjuntos): copiar las direcciones de los adjuntos.
			toCopy = msg.text or "\n".join(att.url for att in msg.attachments if att.url)
			if toCopy:
				api.copyToClip(toCopy)
				ui.message("Copiado")
			else:
				ui.message("No hay texto que copiar")
		else:
			# Tercera pulsación o más: vuelve a empezar leyendo.
			presses = 1
			msg, chatList = self._locateMessage(index)
			if msg is not None:
				self._speakMessage(msg, chatList)
		self._lastPress = (index, time.perf_counter(), presses, msg)

	def _showMessageActions(self, index):
		msg, chatList = self._locateMessage(index)
		if msg is not None:
			self._showActionsFor(msg, chatList)

	def _showCursorActions(self):
		chatList, _method = self._findChatList()
		if chatList is None:
			ui.message(NO_CHAT_LIST_MESSAGE)
			return
		current = self._cursorMessage(chatList)
		if current is None:
			# Sin cursor: el último mensaje, como Alt+flecha arriba.
			self._showMessageActions(0)
			return
		self._showActionsFor(_parseMessage(*current), chatList)

	def _dumpMessage(self):
		"""Herramienta temporal: vuelca al registro el árbol completo del mensaje
		del cursor, para estudiar cómo expone Teams imágenes y otros contenidos.
		Usa el nivel info a propósito, porque lo pide el usuario: incluye el texto del mensaje."""
		chatList, _method = self._findChatList()
		if chatList is None:
			ui.message(NO_CHAT_LIST_MESSAGE)
			return
		current = self._cursorMessage(chatList) or next(_iterMessages(chatList), None)
		if current is None:
			ui.message("No hay mensajes cargados")
			return
		log.info("teamsChat: volcado del mensaje\n" + "\n".join(_dumpTree(current[0])))
		ui.message("Mensaje volcado en el registro de NVDA")

	def _showActionsFor(self, msg, chatList):
		myName = self._getMyName(chatList) if msg.quoteText is not None else self._myName
		actions = self._buildActions(msg)
		wx.CallAfter(self._runActionsDialog, msg.speechText(myName), actions)

	def _buildActions(self, msg):
		"""Lista de (etiqueta, función). Primero lo más probable:
		la acción por defecto de cada adjunto y abrir cada enlace."""
		default = config.conf[CONF_SECTION]["attachmentAction"]
		first, middle, rest = [], [], []
		for att in msg.attachments:
			options = [
				("viewer", "Abrir en el visor de Teams", partial(self._openInViewer, att)),
				("download", "Descargar", partial(self._downloadAttachment, att)),
			]
			if att.url:
				options.append(("browser", "Abrir en el navegador", partial(_openUrl, att.url)))
			for key, label, func in options:
				(first if key == default else rest).append((f"{label}: {att.name}", func))
			if att.url:
				rest.append((
					f"Copiar dirección del adjunto: {att.name}",
					partial(self._copy, att.url, "Dirección copiada"),
				))
		for number, image in enumerate(msg.images, 1):
			suffix = "" if len(msg.images) == 1 else f" {number}"
			first.append((f"Abrir imagen{suffix}", partial(self._openImage, image)))
			first.append((f"Opciones de la imagen{suffix}", partial(self._openImageMenu, image)))
		for text, url in msg.links:
			first.append((f"Abrir enlace: {text}", partial(_openUrl, url)))
			rest.append((f"Copiar dirección del enlace: {text}", partial(self._copy, url, "Dirección copiada")))
		if msg.text:
			middle.append(("Copiar texto", partial(self._copy, msg.text, "Copiado")))
		middle.append(("Abrir menú de opciones de Teams", partial(self._openMessageMenu, msg)))
		return first + middle + rest

	def _runActionsDialog(self, summary, actions):
		gui.mainFrame.prePopup()
		dialog = MessageActionsDialog(gui.mainFrame, summary, [label for label, _func in actions])
		result = dialog.ShowModal()
		selection = dialog.actionsList.GetSelection()
		dialog.Destroy()
		gui.mainFrame.postPopup()
		if result == wx.ID_OK and selection != wx.NOT_FOUND:
			# Dar tiempo a que el foco vuelva a Teams antes de actuar sobre él.
			wx.CallLater(300, self._runAction, *actions[selection])

	def _runAction(self, label, func):
		# Las etiquetas llevan nombres de archivo y textos del chat: solo en modo depuración.
		log.debug(f"teamsChat: acción {label!r}")
		try:
			func()
		except Exception:
			log.error("teamsChat: falló la acción del mensaje", exc_info=True)
			ui.message("No se pudo completar la acción")

	def _copy(self, text, confirmation):
		api.copyToClip(text)
		ui.message(confirmation)

	def _openInViewer(self, att):
		# Igual que a mano: el adjunto se puede enfocar y su descripción dice
		# "Presione Entrar para abrir el archivo".
		att.obj.setFocus()
		_callLater(FOCUS_DELAY_MS, _pressEnterOn, att.obj)

	def _openImage(self, image):
		# La imagen se puede enfocar; como con los adjuntos, Intro debería abrirla en el visor.
		image.setFocus()
		_callLater(FOCUS_DELAY_MS, _pressEnterOn, image)

	def _openImageMenu(self, image):
		# Como el clic derecho: menú contextual de la imagen, y el usuario elige.
		image.setFocus()
		self._waitForImageFocus(image, FOCUS_POLL_ATTEMPTS)

	def _waitForImageFocus(self, image, attemptsLeft):
		# Mayúsculas+F10 solo con el foco ya en la imagen: si no, abriría otro menú.
		if api.getFocusObject() == image:
			_sendKey("shift+f10")
			_callLater(MENU_POLL_MS * 5, self._logOpenMenu)
			return
		if attemptsLeft > 0:
			_callLater(MENU_POLL_MS, self._waitForImageFocus, image, attemptsLeft - 1)
			return
		log.debug("teamsChat: el foco no llegó a la imagen")
		ui.message("No se pudo abrir el menú de la imagen")

	def _logOpenMenu(self):
		"""Anota las opciones del menú abierto, para conocer las de las imágenes."""
		focus = api.getFocusObject()
		if _role(focus) != Role.MENUITEM:
			log.debug(f"teamsChat: tras Mayúsculas+F10 el foco está en {_role(focus)} {_name(focus)!r}")
			return
		names = [_name(o) for o in _children(focus.parent)]
		log.debug(f"teamsChat: menú de la imagen: {names!r}")

	def _downloadAttachment(self, att):
		# Igual que a mano: menú contextual del adjunto y opción "Descargar",
		# que Teams guarda directamente en la carpeta de descargas.
		att.obj.setFocus()
		self._waitForFocus(att, FOCUS_POLL_ATTEMPTS)

	def _waitForFocus(self, att, attemptsLeft):
		"""Abre el menú contextual solo cuando el foco ya está en el adjunto:
		si no, Mayúsculas+F10 puede abrir otro menú (por ejemplo, el de Sistema)."""
		if api.getFocusObject() == att.obj:
			_sendKey("shift+f10")
			_callLater(MENU_POLL_MS, self._clickMenuItem, DOWNLOAD_ITEM_NAME, MENU_POLL_ATTEMPTS)
			return
		if attemptsLeft > 0:
			_callLater(MENU_POLL_MS, self._waitForFocus, att, attemptsLeft - 1)
			return
		# El botón "Más acciones" funciona aunque Teams esté en segundo plano:
		# si el usuario cambió de ventana, el menú se abriría detrás.
		focus = api.getFocusObject()
		if focus is None or focus.appModule is not self:
			log.debug("teamsChat: Teams ya no tiene el foco; descarga cancelada")
			ui.message("Acción cancelada: el foco cambió")
			return
		# El foco no llegó: usar el botón "Más acciones" del propio adjunto.
		button = _findDescendant(att.obj, lambda o: _role(o) == Role.MENUBUTTON, 8)
		if button is None:
			log.debug("teamsChat: el foco no llegó al adjunto y no tiene botón Más acciones")
			ui.message("No se pudo abrir el menú del adjunto")
			return
		log.debug(f"teamsChat: el foco no llegó al adjunto; uso el botón {_name(button)!r}")
		button.doAction()
		_callLater(MENU_POLL_MS, self._clickMenuItem, DOWNLOAD_ITEM_NAME, MENU_POLL_ATTEMPTS)

	def _clickMenuItem(self, wanted, attemptsLeft):
		"""Espera a que se abra el menú y elige la opción cuyo nombre empieza por wanted."""
		focus = api.getFocusObject()
		if focus is None or focus.appModule is not self:
			# El usuario cambió de ventana con el menú ya pedido.
			log.debug("teamsChat: Teams perdió el foco esperando el menú")
			self._closeMenuOnReturn = True
			ui.message("Acción cancelada: el foco cambió")
			return
		if _role(focus) != Role.MENUITEM:
			if attemptsLeft > 0:
				_callLater(MENU_POLL_MS, self._clickMenuItem, wanted, attemptsLeft - 1)
			else:
				log.debug(f"teamsChat: no se abrió el menú; foco en {_role(focus)} {_name(focus)!r}")
				ui.message("No se abrió el menú del adjunto")
			return
		menu = focus.parent
		item = _findDescendant(
			menu,
			lambda o: _role(o) == Role.MENUITEM and _name(o).strip().lower().startswith(wanted.lower()),
			3,
		)
		if item is None:
			# Se abrió un menú que no es el del adjunto: cerrarlo para no dejarlo abierto.
			names = [_name(o) for o in _children(menu)]
			log.debug(f"teamsChat: opción {wanted!r} no encontrada; menú: {names!r}")
			_sendKey("escape")
			ui.message(f"No se encontró la opción {wanted}")
			return
		# Igual que a mano: ir a la opción y pulsar Intro. Teams no siempre
		# acepta la activación directa (doAction) igual que el teclado.
		log.debug(f"teamsChat: eligiendo opción de menú {_name(item)!r}")
		if item != focus:
			item.setFocus()
		_callLater(FOCUS_DELAY_MS, _pressEnterOn, item, self._menuLeftOpen)

	def _menuLeftOpen(self):
		focus = api.getFocusObject()
		if focus is not None and focus.appModule is self:
			# Seguimos en Teams: si el menú sigue abierto, se cierra ya.
			self._closeLeftoverMenu()
		else:
			self._closeMenuOnReturn = True

	def _focusComposeBox(self):
		box = self._findComposeBox()
		if box is None:
			ui.message("No se encontró el cuadro de redacción. Abre un chat.")
			return
		box.setFocus()

	def _findComposeBox(self):
		"""El cuadro de redacción es el campo editable multilínea del panel del chat,
		fuera de la lista de mensajes."""
		pane = self._findMessagePane()
		if pane is None:
			log.debug("teamsChat: panel del chat no encontrado")
			return None
		queue = deque([pane])
		visited = 0
		while queue and visited < MAX_PANE_NODES:
			node = queue.popleft()
			visited += 1
			if _domId(node) == CHAT_LIST_ID:
				continue  # No recorrer los mensajes.
			try:
				states = node.states
			except Exception:
				states = set()
			if State.EDITABLE in states and State.MULTILINE in states:
				return node
			queue.extend(_children(node))
		log.debug(f"teamsChat: cuadro de redacción no encontrado tras {visited} nodos")
		return None

	def _findMessagePane(self):
		"""Contenedor común de la lista de mensajes y el cuadro de redacción."""
		starts = [api.getFocusObject()]
		chatList, _method = self._findChatList()
		if chatList is not None:
			starts.append(chatList)
		for obj in starts:
			for _ in range(MAX_ANCESTOR_DEPTH):
				if obj is None:
					break
				if _domId(obj) == MESSAGE_PANE_ID:
					return obj
				obj = obj.parent
		return None

	def _openMessageMenu(self, msg):
		# Enfocar antes el mensaje: Teams solo muestra su barra de opciones
		# cuando el mensaje tiene el foco o el ratón encima.
		try:
			msg.body.setFocus()
		except Exception:
			log.debugWarning("teamsChat: no se pudo enfocar el mensaje", exc_info=True)
		# El botón "Más opciones de mensajes" es el primer botón dentro del cuerpo.
		button = next((c for c in _children(msg.body) if _role(c) == Role.BUTTON), None)
		if button is not None:
			try:
				button.doAction()
				log.debug(f"teamsChat: botón pulsado: {button.name!r}")
				return
			except Exception:
				log.debugWarning("teamsChat: no se pudo pulsar el botón de opciones", exc_info=True)
		else:
			log.debug("teamsChat: el mensaje no tiene botón de opciones")
		# Alternativa: menú contextual con Mayúsculas+F10 sobre el mensaje enfocado.
		try:
			_sendKey("shift+f10")
			log.debug("teamsChat: enviado Mayúsculas+F10")
		except Exception:
			log.error("teamsChat: no se pudo abrir el menú del mensaje", exc_info=True)
			ui.message("No se pudo abrir el menú del mensaje")


def _positionText(index):
	return "el último" if index == 0 else f"{index + 1}º desde abajo"


def _makeScript(name, doc, handler):
	def script(self, gesture):
		handler(self, gesture)
	script.__name__ = f"script_{name}"
	script.__doc__ = doc
	script.category = SCRIPT_CATEGORY
	# Que también hable en el modo de voz "a petición".
	script.speakOnDemand = True
	# Marca para reconocer nuestros scripts en getScript.
	script.teamsChatScript = True
	return script


for _i in range(10):
	setattr(AppModule, f"script_readMessage{_i}", _makeScript(
		f"readMessage{_i}",
		f"Lee el mensaje {_i} del chat ({_positionText(_i)}). Dos pulsaciones lo copian.",
		lambda self, gesture, i=_i: self._readMessage(i),
	))
	setattr(AppModule, f"script_messageActions{_i}", _makeScript(
		f"messageActions{_i}",
		f"Muestra las acciones del mensaje {_i} del chat ({_positionText(_i)}): "
		"copiar, menú de Teams, enlaces y adjuntos.",
		lambda self, gesture, i=_i: self._showMessageActions(i),
	))
del _i

AppModule.script_focusComposeBox = _makeScript(
	"focusComposeBox",
	"Lleva el foco al cuadro de redacción del chat abierto.",
	lambda self, gesture: self._focusComposeBox(),
)
AppModule.script_olderMessage = _makeScript(
	"olderMessage",
	"Lee el mensaje anterior al último leído. Sin mensaje leído, empieza por el último.",
	lambda self, gesture: self._moveCursor(gesture, older=True),
)
AppModule.script_newerMessage = _makeScript(
	"newerMessage",
	"Lee el mensaje siguiente al último leído.",
	lambda self, gesture: self._moveCursor(gesture, older=False),
)
AppModule.script_cursorActions = _makeScript(
	"cursorActions",
	"Muestra las acciones del último mensaje leído.",
	lambda self, gesture: self._showCursorActions(),
)
AppModule.script_dumpMessage = _makeScript(
	"dumpMessage",
	"Desarrollo: vuelca al registro de NVDA la estructura del último mensaje leído.",
	lambda self, gesture: self._dumpMessage(),
)
