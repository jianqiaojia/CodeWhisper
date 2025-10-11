namespace Microsoft.Core
{
    using System;


    public class ExtService : IExtService
    {
        private readonly ILogger _logger1;

        public ExtService(ILoggerFactory loggerFactory)
        {
            loggerFactory = loggerFactory.ThrowIfNull(nameof(loggerFactory));
            _logger1 = loggerFactory.CreateLogger<ExtService>();
          
        }

     }
}
