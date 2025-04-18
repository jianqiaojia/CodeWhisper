namespace Microsoft.WalletService.Core
{
    using System;
    using System.Collections.Concurrent;
    using System.Collections.Generic;
    using System.IO;
    using System.Linq;
    using System.Reflection;
    using System.Threading;
    using System.Threading.Tasks;
    using System.Timers;

    using global::Azure.Storage.Blobs;

    using Microsoft.AspNetCore.Mvc;
    using Microsoft.Extensions.Logging;
    using Microsoft.Pay.Common;
    using Microsoft.WalletService.Contract.V1;
    using Microsoft.WalletService.Core.Providers.ExpressCheckout;

    using Newtonsoft.Json;
    using Newtonsoft.Json.Linq;

    using StackExchange.Redis;

    public class ExpressCheckoutService : IExpressCheckoutService
    {
        private readonly ILogger _logger1;

        public ExpressCheckoutService(ILoggerFactory loggerFactory)
        {
            loggerFactory = loggerFactory.ThrowIfNull(nameof(loggerFactory));
            _logger1 = loggerFactory.CreateLogger<ExpressCheckoutService>();
          
        }

     }
}
