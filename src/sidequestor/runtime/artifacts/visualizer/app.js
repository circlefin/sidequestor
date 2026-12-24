/* Default quest artifact: the quest replay, fed by the read-only artifact bridge. */
'use strict';
SQArtifact.ready().then(() => SQQuestVisualizer.mount(() => SQArtifact.get('visualization')));
