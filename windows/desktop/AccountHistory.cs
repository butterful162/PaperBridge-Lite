namespace PaperBridge;

sealed class AccountHistory
{
    string lastPath="", summary="";
    public string Display(string path,string label)
    {
        if(label.Contains("订阅暂不可用")&&lastPath==path&&summary!="")
            return label+"（上次查询 "+summary+"）";
        lastPath=path;
        summary=label.Contains("***@")?label:"";
        return label;
    }
}
