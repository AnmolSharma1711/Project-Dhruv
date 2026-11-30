import asyncio
import json
import logging
import re
import time
import unicodedata
import httpx

from .navigation import POINTS, request


def words(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join("".join(" " if unicodedata.category(c).startswith("P") else c for c in text).split())


WAKE = re.compile(r"^(?:(?:hello|hey|hi|हेलो|हैलो|नमस्ते) (?:dhruv|druv|drew|drove|ध्रुव|ध्रुव्|ड्रू)|hello robot|conversation mode)(?: |$)")
EXPLORE = {"exploration mode", "go explore", "explore the room", "start exploration", "एक्सप्लोरेशन मोड"}
STOP_TOUR = {"stop exploration", "stop exploring", "stop the tour", "end tour", "sleep", "सो जाओ"}


# Navigation updates come from the bridge. Dialogue must not announce a trip.
TRAVEL_CLAIM = re.compile(
    r"\b(?:arrived|reached|arriving|we(?:\s+are|'re|’re)\s+(?:now\s+)?(?:at|heading|moving)|"
    r"here we are|welcome to (?:checkpoint |point )?p\s*[1-6]|taking you to|on (?:our|my) way)\b"
    r"|पहुँच|पहुंच|पहोंच|हम.{0,12}(?:पर हैं|जा रहे)", re.I)
NUMBER_WORDS = ("one", "two", "three", "four", "five", "six")


def spoken_point(phrase):
    match = re.fullmatch(r"(?:checkpoint\s+)?(?:p|pee|point)\s*(one|two|three|four|five|six|[1-6])", phrase)
    if match:
        number = match[1]
        return "p" + (number if number.isdigit() else str(NUMBER_WORDS.index(number) + 1))


class Guide:
    def __init__(self, providers, camera, data, nav=request):
        self.providers = providers
        self.camera = camera
        self.nav = nav
        self.catalog = json.loads((data / "locations.json").read_text(encoding="utf8"))
        if set(self.catalog) != POINTS:
            raise ValueError("locations.json must contain the eight SLAM checkpoints")
        self.aliases = {}
        for key, record in self.catalog.items():
            if not isinstance(record["facts"], str) or not isinstance(record["aliases"], list):
                raise ValueError("Invalid exhibit record")
            for alias in [key, *record["aliases"]]:
                alias = words(alias)
                if not alias or self.aliases.setdefault(alias, key) != key:
                    raise ValueError("Empty or ambiguous checkpoint alias")
        self.standby = False
        self.tour = []
        self.tour_target = None
        self.continue_at = None
        self.pending = None
        self.proposed = None

    def accepts(self, text):
        cleaned = words(text)
        return not self.standby or WAKE.match(cleaned) or any(cleaned == cmd or cleaned.startswith(cmd + " ") for cmd in EXPLORE)

    def end_tour(self):
        self.tour.clear()
        self.tour_target = None
        self.continue_at = None

    async def next_stop(self, state):
        if not self.tour or state["mode"] != "ready":
            self.end_tour()
            return
        point = self.tour.pop(0)
        self.continue_at = None
        self.tour_target = point
        await self.nav("go", point=point, revision=state["revision"])

    async def describe_stop(self, point):
        details = [self.say(f"We have reached {point}.", f"हम {point} पहुँच गए हैं।")]
        facts = self.catalog[point]["facts"]
        if facts:
            details.append(facts)
        for kind in ("face", "scene"):
            try:
                result = await self.camera.observe(kind, "Describe the surroundings briefly.")
                if kind == "scene" and not result.get("current_scene"):
                    raise ValueError("Detailed scene unavailable")
                if kind == "face" and result.get("visitor") not in (None, "unknown"):
                    details.append(self.say("Hello ", "नमस्ते ") + result["visitor"] + ".")
                if result.get("current_scene"):
                    details.append(result["current_scene"])
            except (TimeoutError, OSError, ValueError, RuntimeError, httpx.HTTPError):
                if kind == "scene":
                    overview = await self.camera.sample("overview")
                    if overview.get("overview"):
                        details.append(overview["overview"])
                continue
        return " ".join(details)

    def say(self, english, hindi):
        return hindi if self.providers.language.startswith("hi") else english

    async def reply(self, history, cues=()):
        text = words(history[-1]["content"])
        for cue in cues:
            text = words(cue.sub("", text))
        wake = WAKE.match(text)
        if wake:
            self.end_tour()
            self.pending = self.proposed = None
            self.standby = False
            text = text[wake.end():].strip()
        state = await self.nav("status")
        if state["mode"] in {"uncertain", "moving"}:
            raise RuntimeError("Navigation owns robot")
        if wake and not text:
            if state["mode"] != "ready":
                return self.say("Hello. Please confirm my starting checkpoint in AMCL.", "नमस्ते। पहले मेरी लोकेशन सेट करें।")
            return self.say(f"Hello. We are at {state['current']}. What would you like to know?",
                            f"नमस्ते। हम {state['current']} पर हैं। आप क्या जानना चाहते हैं?")
        if state["mode"] != "ready" and text in {"where are we", "where am i", "हम कहाँ हैं"}:
            return self.say("Please localize me first.", "पहले मेरी लोकेशन सेट करें।")
        if text in STOP_TOUR:
            self.end_tour()
            self.pending = self.proposed = None
            self.standby = text in {"sleep", "सो जाओ"}
            return self.say("Okay, stopping here.", "ठीक है, यहीं रुकते हैं।")
        for prefix in EXPLORE:
            if text.startswith(prefix + " "):
                text = text[len(prefix):].strip()
                self.standby = False
                break
        if text in EXPLORE:
            self.end_tour()
            self.standby = False
            self.pending = self.proposed = None
            if state["mode"] != "ready":
                return self.say("Please localize me first.", "पहले मेरी लोकेशन सेट करें।")
            self.proposed = ("tour", state["revision"])
            return self.say("Shall I tour the exhibit checkpoints from p1 to p6?",
                            "क्या मैं पी वन से पी सिक्स तक प्रदर्शनी का दौरा शुरू करूँ?")
        if self.standby:
            return None
        pending, self.pending, self.proposed = self.pending, None, None
        if pending and text in {"yes", "yes please", "confirm", "go ahead", "हाँ", "हां", "जी हाँ", "चलो"}:
            target, revision, deadline = pending
            if time.monotonic() <= deadline and revision == state["revision"]:
                # Persist intent on the host before returning. The supervisor immediately suspends voice.
                if target == "tour":
                    self.tour = [f"p{i}" for i in range(1, 7) if f"p{i}" != state["current"]]
                    await self.next_stop(state)
                else:
                    self.end_tour()
                    await self.nav("go", point=target, revision=revision)
                    logging.info("Navigation bridge accepted %s", target)
                return None
            return self.say("That request expired. Please ask again.", "कृपया फिर से जगह बताइए।")
        if pending and text in {"no", "cancel", "नहीं", "रद्द"}:
            return self.say("Okay, staying here.", "ठीक है, हम यहीं रहेंगे।")
        english = re.fullmatch(r"(?:(?:could you|can you|please) )?(?:go(?: to)?|navigate to|take me to|let s go to|move to|head to|drive to) (.+?)(?: please)?", text)
        hindi = re.fullmatch(r"(?:मुझे |चलो )?(.+?)(?: पर| पे| तक)? (?:ले चलो|ले चलिए|चलो|चलिए|जाओ|जाइए)", text)
        direction = english or hindi
        tour_choice = (pending and pending[0] == "tour") or self.tour_target is not None
        if direction or text == "take me there" or (tour_choice and spoken_point(text)):
            self.end_tour()
            phrase = direction[1] if direction else text
            target = self.aliases.get(phrase) or spoken_point(phrase)
            if not target and not re.search(r"\b(?:and|or|then|except)\b| और | या ", phrase):
                resolved = await self.providers.destination(history, self.catalog)
                target = resolved if resolved in POINTS else None
            if not target:
                return self.say("Which checkpoint? Please say go to and its name.",
                                "कौन सा चेकपॉइंट? कृपया जगह का नाम बताइए।")
            if state["mode"] != "ready":
                return self.say("Please have the operator localize me first.", "पहले ऑपरेटर मेरी लोकेशन सेट करें।")
            if state["current"] == target:
                return self.say(f"We are already at {target}.", f"हम पहले से {target} पर हैं।")
            logging.info("Navigation confirmation requested for %s", target)
            self.proposed = target, state["revision"]
            return self.say(f"Shall I take you to {target}?", f"क्या मैं आपको {target} तक ले चलूँ?")
        if text in {"where are we", "where am i", "where are you", "हम कहाँ हैं", "हम अभी कहाँ हैं"}:
            return self.say(f"We are at {state['current']}.", f"हम {state['current']} पर हैं।")
        context = {"current_checkpoint": state["current"], "last_confirmed_arrival": state["last"],
                   "exhibits": self.catalog}
        if text in {"explain this project", "what does this exhibit do", "explain this exhibit", "tell me about this project"}:
            facts = self.catalog.get(state["current"], {}).get("facts", "")
            return facts or self.say("There is no exhibit description for this checkpoint yet.",
                                     "इस स्थान के लिए अभी जानकारी दर्ज नहीं है।")
        # Select the camera locally so ordinary questions need just one cloud request.
        # This decision has no access to the motion interface.
        kind = await self.providers.perception_needed(history)
        if kind in {"face", "scene"}:
            try:
                context["observation"] = await self.camera.observe(kind, history[-1]["content"])
            except (TimeoutError, OSError, ValueError, RuntimeError, httpx.HTTPError):
                context["observation"] = {"unavailable": True}
        obs = context.get("observation", {})
        if kind == "face" and obs.get("visitor"):
            if obs["visitor"] == "unknown":
                return self.say("I do not recognize a visitor in this frame.", "मुझे इस तस्वीर में कोई परिचित व्यक्ति नहीं दिखा।")
            return self.say("I recognize ", "मैंने पहचाना, ") + obs["visitor"] + ". " + obs.get("context", "")
        if kind == "scene" and obs.get("current_scene"):
            return obs["current_scene"]
        try:
            reply = await self.providers.answer(history, context)
            if TRAVEL_CLAIM.search(reply):
                logging.info("Replaced generated travel statement with bridge status")
                status = await self.nav("status")
                if status["mode"] == "ready":
                    return self.say(f"My confirmed checkpoint is {status['current']}. To travel, say go to and the checkpoint.",
                                    f"मेरा पुष्ट स्थान {status['current']} है। जाने के लिए चेकपॉइंट बताइए।")
                return self.say("I cannot confirm an arrival.", "मैं पहुँचने की पुष्टि नहीं कर सकता।")
            return reply
        except httpx.RequestError:
            observation = context.get("observation", {})
            facts = self.catalog.get(state["current"], {}).get("facts", "")
            return (observation.get("current_scene") or observation.get("context") or
                    self.say("I cannot reach the chat service right now.", "अभी चैट सेवा उपलब्ध नहीं है।")
                    + (" " + facts if facts else ""))

    def delivered(self):
        if self.proposed:
            self.pending = (*self.proposed, time.monotonic() + 45)
            self.proposed = None
