"""外部への要求を行わないリハーサル用の返答・表情・音声。"""

from ravora.speech import LocalSpeech


class FixtureText:
    def __init__(self):
        self.memories = []
        self.character_plan = None

    def set_character_plan(self, plan):
        self.character_plan = plan

    def set_memories(self, memories):
        self.memories = memories[:10]

    def stream(self, comment, history):
        text = 'Welcome back. Let us take a quiet moment together. What would you like to talk about?'
        if self.memories:
            text = self.memories[0]['summary'].replace('Viewer said they ', 'You mentioned that you ', 1)
            text += ' Would you like to tell me more about that?'
        if self.character_plan is not None:
            from ravora.ray_character import public_fixture

            text = public_fixture(
                text, expression=self.character_plan.expression, motion=self.character_plan.motion
            )
        for i in range(0, len(text), 9):
            yield text[i : i + 9]


class FixtureReaction:
    def classify(self, comment):
        return {'reaction': 'joy', 'scores': {}, 'source': 'offline-fixture'}


class FixtureSpeech:
    def create(self, text, output):
        with LocalSpeech() as voice:
            return voice.create(text, output)


FixtureText.stream.ray_public_output = True
