"""Stable PIR and ROI classifications for old and new event records."""

CATEGORIES = ('pir_idle', 'pir_detected', 'roi1', 'roi2', 'roi3', 'system')
INTRUSION_KINDS = ('roi_intrusion', 'warning', 'critical', 'reannouncement', 'review_required')


def category_for(event):
    if event.get('kind') == 'pir_clear':
        return 'pir_idle'
    if event.get('kind') == 'pir_motion':
        return 'pir_detected'
    track = event.get('track') or {}
    if event.get('kind') in INTRUSION_KINDS and track.get('roi') in (1, 2, 3):
        return 'roi' + str(track['roi'])
    if event.get('pir') is True:
        return 'pir_detected'
    if event.get('pir') is False:
        return 'pir_idle'
    return 'system'
