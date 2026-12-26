using System.Diagnostics;
using System.IO;
using System.Windows;

namespace PaperBridge;
static class Program
{
    [STAThread]
    static int Main(string[] args)
    {
        if(args is not ["--window"]||Environment.GetEnvironmentVariable("PAPERBRIDGE_SUPERVISED_RESOURCE_MODE")!="low-memory")return 2;
        using var mutex=new Mutex(true,@"Local\PaperBridge-Lite-Window",out bool owner);
        if(!owner||!MemoryMode.Initialize())return 2;
        return new Application().Run(new Shell(false,null));
    }
}
