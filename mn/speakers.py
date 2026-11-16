"""Speaker evidence is independent of capture channels; never resolve voices from invites."""
import json
import math
import re
from urllib.parse import urlsplit


# Local speech named from context (mic = me), a diarized cluster, a user rename, or a Zoom
# display name matched by time overlap. Each is shown as-is with its provenance.
NAMED = ('context_inferred', 'diarized', 'user_named', 'platform_mapped')


def channel(segment):
    value = segment.get('audio_channel')
    if value in ('mic', 'system', 'platform', 'unknown'):
        return value
    # Legacy capture rows only. This compatibility inference is never an identity.
    if segment.get('source') in ('zoom', 'meet'):
        return 'platform'
    return 'system' if segment.get('speaker') == 'Others' else 'mic'


def local(segment, track):
    return {**segment, 'audio_channel': track, 'speaker_id': None,
            'speaker_provenance': 'audio_channel', 'speaker_confidence': None,
            'speaker_evidence': {'channel': track, 'identity_verified': False}}


def storage(segment, source):
    """Conservative legacy defaults; a display label is not an account identifier."""
    track = segment.get('audio_channel') or ('platform' if source in ('zoom', 'meet') else channel(segment))
    if track not in ('mic', 'system', 'platform', 'unknown'):
        raise ValueError('Invalid audio channel')
    confidence = segment.get('speaker_confidence')
    if confidence is not None and (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                                   or not math.isfinite(confidence) or not 0 <= confidence <= 1):
        raise ValueError('Invalid speaker confidence')
    provenance = segment.get('speaker_provenance') or ('platform_display_name' if track == 'platform' else 'audio_channel')
    if provenance not in ('audio_channel', 'platform_display_name', 'platform_participant', 'unknown') + NAMED:
        raise ValueError('Invalid speaker provenance')
    evidence = segment.get('speaker_evidence', {})
    if isinstance(evidence, str):
        evidence = json.loads(evidence)
    if not isinstance(evidence, dict):
        raise ValueError('Invalid speaker evidence')
    encoded = json.dumps(evidence, sort_keys=True, allow_nan=False)
    if len(encoded) > 4000:
        raise ValueError('Speaker evidence exceeds bound')
    identifier = segment.get('speaker_id')
    if identifier is not None and (not isinstance(identifier, str) or not 1 <= len(identifier) <= 200):
        raise ValueError('Invalid participant identifier')
    return track, identifier, provenance, confidence, encoded


def zoom_id(location):
    """Only a known HTTPS Zoom join URL pins a meeting; never parse attendees/title."""
    for token in str(location or '').split():
        try:
            parsed = urlsplit(token)
            if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port is not None
                    or not parsed.hostname or not (parsed.hostname == 'zoom.us' or parsed.hostname.endswith('.zoom.us'))):
                continue
            match = re.fullmatch(r'/(?:j|my)/(\d{9,11})/?', parsed.path)
            if match:
                return match[1]
        except ValueError:
            continue
    return None


def label(segment):
    if segment.get('speaker_provenance') in NAMED:
        return segment.get('speaker') or 'Unknown'
    if channel(segment) in ('mic', 'system'):
        return 'Microphone (identity unknown)' if channel(segment) == 'mic' else 'System audio (identity unknown)'
    return segment.get('speaker') or 'Unknown'


def guidance():
    return ('Audio channels are not speaker identities. Microphone audio may include anyone in the room; '
            'labels marked context_inferred (mic owner from calendar context), user_named, platform_mapped '
            'or diarized (Remote/Room speaker N = one distinct voice) are the attributed speaker; '
            'system audio may include multiple participants or media. Platform display names are provider-reported '
            'labels, not verified account identities; duplicate names and guests remain ambiguous. '
            'Never infer a speaker, task owner, or the note owner from invites, a name match, ordering, '
            'elimination, or channel labels. Unknown stays unknown; use "a speaker" when evidence is absent.')
