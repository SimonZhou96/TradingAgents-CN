from langchain_core.callbacks.usage import get_usage_metadata_callback, UsageMetadataCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from tradingagents.llm_adapters.deepseek_adapter import ChatDeepSeek


def test_deepseek_standard_invoke_preserves_usage_and_config(monkeypatch):
    def generate(self,messages,**kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content='OK',
            usage_metadata={'input_tokens':3,'output_tokens':2,'total_tokens':5}))],
            llm_output={'model_name':'deepseek-test','token_usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    monkeypatch.setattr(ChatDeepSeek,'_generate',generate)
    model=ChatDeepSeek(api_key='test-key-only-for-unit-test',model='deepseek-test')
    explicit=UsageMetadataCallbackHandler()
    with get_usage_metadata_callback() as callback:
        response=model.invoke('test',config={'callbacks':[explicit]})
    assert response.content=='OK'
    assert response.response_metadata['model_name']=='deepseek-test'
    assert callback.usage_metadata['deepseek-test']['total_tokens']==5
    assert explicit.usage_metadata['deepseek-test']['total_tokens']==5


def test_explicit_and_context_callback_are_not_double_counted(monkeypatch):
    monkeypatch.setattr(ChatDeepSeek,'_generate',lambda *a,**k:ChatResult(generations=[ChatGeneration(message=AIMessage(
        content='OK',usage_metadata={'input_tokens':1,'output_tokens':1,'total_tokens':2}))],llm_output={'model_name':'deepseek-test'}))
    model=ChatDeepSeek(api_key='test-key-only-for-unit-test',model='deepseek-test')
    with get_usage_metadata_callback() as callback:
        model.invoke('test',config={'callbacks':[callback]})
    assert callback.usage_metadata['deepseek-test']['total_tokens']==2
