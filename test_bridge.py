from unittest.mock import patch
import io, zipfile, os
from fastapi.testclient import TestClient
import main
c=TestClient(main.app)
def test_private():
    with patch.object(main, 'original') as fetch:
        for path in ['/activity/1','/activity/1/fit','/activity/1/original','/metrics/vo2_max?start_date=2026-12-23']:
            assert c.get(path).status_code==401
        fetch.assert_not_called()

def test_missing():
    with patch.dict(os.environ, API_TOKEN='test'), patch.object(main,'garmin_json',return_value={'activityId':1}), patch.object(main,'original',return_value=b'bad'):
        data=c.get('/activity/1',headers={'Authorization':'Bearer test'}).json()['activity']
        assert data['activityId']==1 and data['fit']['complete'] is False

def test_local_fit():
    if not os.getenv('FIT_SAMPLE'):
        import pytest
        pytest.skip('Set FIT_SAMPLE to a local FIT file')
    data=open(os.environ['FIT_SAMPLE'],'rb').read()
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w') as archive:
        archive.writestr('exercise.fit',data)
    overview=main.decode_activity(buf.getvalue())
    assert overview['lap'] and overview['record']
    page=main.decode_activity(data,'record',0,1)
    assert page['next_offset']==1 and page['total']>=len(overview['record'])
    assert main.decode_activity(data,'record',1,1)['rows']!=page['rows']
