import unittest
from base64 import b64encode
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock, patch
import cc_binance_demo_v2 as m
from test_cc_strategy import ClosedCandleStrategyTests
class DemoTests(unittest.TestCase):
 def setUp(self):
  m.pending_close=None
  m.signal_candidate=0
  m.signal_confirmations=0
  self.addCleanup(setattr,m,'pending_close',None)
  m.state_version=None
  self.addCleanup(setattr,m,'state_version',None)
  m.S.pop('next_entry_at',None)
  m.S.pop('last_quote_at',None)
  m.S.update(running=False,symbol='SOLUSDT',leverage=3,price=None,position=None,balance=1000.,trades=[],error='',history=[],pnl=0.,strategy_required=False,strategy_data_ready=False,strategy_signal=None,last_signal_candle=0)
 def position(self,d=1):
  m.S['position']=dict(entry=100.,direction=d,notional=30.,peak=0.)
 def test_stop(self):
  self.position();m.tick(98.9);self.assertIsNone(m.S['position']);self.assertLess(m.S['balance'],1000)
 def test_profit(self):
  self.position();m.tick(104.1);self.assertIsNone(m.S['position']);self.assertGreater(m.S['balance'],1000)
 def test_short(self):
  self.position(-1);m.tick(95.9);self.assertGreater(m.S['balance'],1000)
 def test_trailing(self):
  self.position();m.tick(102);m.tick(101.4);self.assertIsNone(m.S['position'])
 def test_stopped(self):
  for p in range(100,130):m.tick(p)
  self.assertIsNone(m.S['position'])
 def test_entry(self):
  m.S['running']=True
  for p in range(100,123):m.tick(p)
  self.assertIsNotNone(m.S['position'])

 def test_closed_candle_signal_bypasses_old_tick_warmup(self):
  m.S.update(running=True, strategy_required=True, strategy_data_ready=True,
             strategy_signal={'direction':-1,'candle_id':12345,'metrics':{}},
             price=100., last_quote_at=m.time.monotonic(), history=[])
  status=m.automatic_entry_status(m.time.time())
  self.assertEqual(status['phase'],'signal_ready')
  self.assertEqual(status['direction'],-1)

 def test_automatic_entry_uses_one_completed_candle_signal_once(self):
  m.S.update(running=True, strategy_required=True, strategy_data_ready=True,
             strategy_signal={'direction':1,'candle_id':12345,'metrics':{}},
             history=[])
  m.tick(100.)
  self.assertIsNotNone(m.S['position'])
  self.assertEqual(m.S['position']['direction'],1)
  self.assertEqual(m.S['last_signal_candle'],12345)
  first_position=m.S['position']
  m.tick(100.1)
  self.assertEqual(m.S['position'],first_position)

 def test_strategy_mode_fails_closed_when_candle_feed_is_unavailable(self):
  m.S.update(running=True, strategy_required=True, strategy_data_ready=False,
             strategy_signal=None, history=[])
  m.tick(100.)
  self.assertIsNone(m.S['position'])
  self.assertEqual(m.automatic_entry_status(m.time.time())['phase'],'waiting_for_candles')
 def test_entry_requires_three_confirmed_signals(self):
  m.S['running']=True
  for p in range(100,120):m.tick(p)
  m.tick(120)
  self.assertIsNone(m.S['position'])
  m.tick(121)
  self.assertIsNone(m.S['position'])
  m.tick(122)
  self.assertIsNotNone(m.S['position'])
 def test_choppy_prices_do_not_trigger_entry(self):
  m.S['running']=True
  m.S['history']=[100.0]*15+[100.0,101.0,100.0,101.0,100.0]
  m.tick(100.0)
  self.assertIsNone(m.S['position'])
 def test_entry_cooldown(self):
  m.S['running']=True
  with patch.object(m.time,'time',return_value=1000) as clock:
   for p in range(100,123):m.tick(p)
   self.assertIsNotNone(m.S['position'])
   self.assertEqual(m.S['next_entry_at'],1900)
   m.tick(110)
   self.assertIsNone(m.S['position'])
   self.assertEqual(m.S['next_entry_at'],2800)
   clock.return_value=2799
   m.S['history']=list(range(100,120))
   m.tick(120)
   self.assertIsNone(m.S['position'])
   clock.return_value=2800
   m.tick(121)
   self.assertIsNone(m.S['position'])
   m.tick(122)
   m.tick(123)
   self.assertIsNotNone(m.S['position'])
 def test_trade_is_restored_with_realized_balance(self):
  store=Mock()
  self.position()
  with patch.object(m,'ledger',store):
   m.tick(105)
  _,version,state,(_,trade,pnl)=store.save.call_args.args
  closed_balance=m.S['balance']
  m.S.update(balance=1000.,trades=[])
  store.restore.return_value=(version,state,[trade],pnl)
  with patch('builtins.print') as audit_log:
   m.restore_ledger(store)
  self.assertTrue(any('PAPER_DB_AUDIT closed_trades=1' in call.args[0]
                      for call in audit_log.call_args_list))
  self.assertEqual(m.S['trades'],[trade])
  self.assertEqual(m.S['balance'],closed_balance)
 def test_failed_close_retries_with_same_trade_id_and_exit_price(self):
  store=Mock()
  store.save.side_effect=[OSError,None]
  self.position()
  with patch.object(m,'ledger',store):
   with self.assertRaises(m.PaperStorageError):
    m.tick(105)
   self.assertEqual(m.S['trades'],[])
   self.assertEqual(m.S['balance'],1000.)
   m.tick(100)
  self.assertEqual(store.save.call_args_list[0],store.save.call_args_list[1])
  self.assertEqual(m.S['trades'][0]['exit'],105)
  self.assertIsNone(m.S['position'])
 def test_dashboard_close_saves_trade_after_stop(self):
  store=Mock()
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True)
   thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password'}), patch.object(m,'ledger',store):
     auth='Basic '+b64encode(b'admin:test-password').decode()

     def command(action, **options):
      conn=HTTPConnection(*server.server_address,timeout=2)
      try:
       conn.request('POST','/control',m.json.dumps(dict(action=action,**options)),
                    {'Authorization':auth,'Content-Type':'application/json'})
       response=conn.getresponse()
       return response.status,response.read()
      finally:
       conn.close()

     self.assertEqual(command('start',symbol='SOLUSDT',leverage=3)[0],200)
     for price in range(100,123):
      m.tick(price)
     self.assertIsNotNone(m.S['position'])
     m.tick(122.5)
     self.assertEqual(command('stop')[0],200)
     with patch.object(m.time,'monotonic',return_value=m.S['last_quote_at']+46):
      self.assertEqual(command('close')[0],409)
     self.assertIsNone(store.save.call_args.args[-1])
     self.assertEqual(command('close')[0],200)
     self.assertEqual(command('close')[0],409)
     self.assertFalse(m.S['running'])
     self.assertIsNone(m.S['position'])
     self.assertEqual(m.S['trades'][0]['exit'],122.5)
     self.assertGreater(m.S['balance'],1000.)
     self.assertEqual(sum(call.args[-1] is not None for call in store.save.call_args_list),1)
     self.assertEqual(command('short')[0],200)
     self.assertEqual(m.S['position']['direction'],-1)
     self.assertEqual(command('long')[0],409)
     m.tick(119.)
     self.assertEqual(command('close')[0],200)
     self.assertGreater(m.S['trades'][-1]['pnl'],0)
   finally:
    server.shutdown()
    thread.join()

 def test_restores_running_open_position_and_trailing_peak(self):
  store=Mock()
  m.S.update(running=True,symbol='BSBUSDT',leverage=4)
  with patch.object(m,'ledger',store):
   m.open_position(100.,1,4)
   m.tick(102)
  _,version,state,_=store.save.call_args.args
  m.S.update(m.DEFAULT_STATE)
  store.restore.return_value=(version,state,[],0.)
  m.restore_ledger(store)
  self.assertTrue(m.S['running'])
  self.assertEqual(m.S['symbol'],'BSBUSDT')
  self.assertEqual(m.S['leverage'],4)
  self.assertAlmostEqual(m.S['position']['peak'],.02)
  self.assertIsNone(m.S['price'])
  self.assertIsNone(m.S['pnl'])
  m.tick(101.4)
  self.assertIsNone(m.S['position'])
  self.assertEqual(len(m.S['trades']),1)

 def test_conflicting_control_reloads_durable_state(self):
  store=Mock()
  store.save.side_effect=m.PaperStateConflict
  store.restore.return_value=(None,dict(running=False),[],0.)
  with patch.object(m,'ledger',store), self.assertRaises(m.PaperStorageError):
   m.save_state(dict(running=True))
  self.assertFalse(m.S['running'])

 def test_binance_demo_one_time_guard_blocks_reuse(self):
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True)
   thread.start()
   try:
    journal=Mock()
    journal.claim_one_time_test.return_value=False
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password','CC_BINANCE_DEMO_ORDERS_ENABLED':'true'}), patch.object(m,'order_journal',journal):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     conn=HTTPConnection(*server.server_address,timeout=2)
     try:
      request_id='123e4567-e89b-12d3-a456-426614174000'
      conn.request('POST','/binance-demo/open-protected',
                   m.json.dumps({'request_id':request_id,'symbol':'SOLUSDT','direction':'LONG','notional':10,'leverage':1}),
                   {'Authorization':auth,'Content-Type':'application/json'})
      response=conn.getresponse()
      body=response.read()
      self.assertEqual(response.status,409)
      self.assertIn(b'one_time_limit_reached',body)
      journal.reserve.assert_not_called()
     finally:
      conn.close()
   finally:
    server.shutdown()
    thread.join()

 def test_binance_demo_order_entry_disabled_by_default(self):
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True)
   thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password','CC_BINANCE_DEMO_ORDERS_ENABLED':''}):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     conn=HTTPConnection(*server.server_address,timeout=2)
     try:
      conn.request('POST','/binance-demo/open-protected',
                   m.json.dumps({'symbol':'SOLUSDT','direction':'LONG'}),
                   {'Authorization':auth,'Content-Type':'application/json'})
      response=conn.getresponse()
      body=response.read()
      self.assertEqual(response.status,403)
      self.assertIn(b'order entry is disabled',body)
     finally:
      conn.close()
   finally:
    server.shutdown()
    thread.join()


 def test_apply_settings_saves_leverage_without_starting_bot(self):
  store=Mock()
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True);thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password'}),patch.object(m,'ledger',store):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     conn=HTTPConnection(*server.server_address,timeout=2)
     try:
      conn.request('POST','/control',m.json.dumps({'action':'apply','symbol':'SOLUSDT','leverage':5}),
                   {'Authorization':auth,'Content-Type':'application/json'})
      response=conn.getresponse();body=response.read()
      self.assertEqual(response.status,200,body)
      self.assertFalse(m.S['running'])
      self.assertEqual(m.S['symbol'],'SOLUSDT')
      self.assertEqual(m.S['leverage'],5)
      saved_state=store.save.call_args.args[2]
      self.assertFalse(saved_state['running'])
      self.assertEqual(saved_state['leverage'],5)
     finally: conn.close()
   finally:
    server.shutdown();thread.join()

 def test_apply_settings_refuses_changes_with_open_position(self):
  self.position()
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True);thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password'}):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     conn=HTTPConnection(*server.server_address,timeout=2)
     try:
      conn.request('POST','/control',m.json.dumps({'action':'apply','symbol':'SOLUSDT','leverage':5}),
                   {'Authorization':auth,'Content-Type':'application/json'})
      response=conn.getresponse();response.read()
      self.assertEqual(response.status,409)
      self.assertEqual(m.S['leverage'],3)
      self.assertIsNotNone(m.S['position'])
      self.assertFalse(m.S['running'])
     finally: conn.close()
   finally:
    server.shutdown();thread.join()

 def test_paper_controls_accept_eth_and_bnb_without_enabling_exchange_orders(self):
  store=Mock()
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True);thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password','CC_BINANCE_DEMO_ORDERS_ENABLED':''}),patch.object(m,'ledger',store):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     for symbol in ('ETHUSDT','BNBUSDT'):
      conn=HTTPConnection(*server.server_address,timeout=2)
      try:
       conn.request('POST','/control',m.json.dumps({'action':'apply','symbol':symbol,'leverage':3}),
                    {'Authorization':auth,'Content-Type':'application/json'})
       response=conn.getresponse();body=response.read()
       self.assertEqual(response.status,200,body)
       self.assertEqual(m.S['symbol'],symbol)
       self.assertFalse(m.S['running'])
       conn.request('POST','/control',m.json.dumps({'action':'start','symbol':symbol,'leverage':3}),
                    {'Authorization':auth,'Content-Type':'application/json'})
       response=conn.getresponse();body=response.read()
       self.assertEqual(response.status,200,body)
       self.assertTrue(m.S['running'])
       self.assertEqual(m.S['symbol'],symbol)
       m.S['running']=False
      finally: conn.close()
   finally:
    server.shutdown();thread.join()

 def test_paper_controls_reject_unsupported_symbols(self):
  with m.ThreadingHTTPServer(('127.0.0.1',0),m.Handler) as server:
   thread=Thread(target=server.serve_forever,daemon=True);thread.start()
   try:
    with patch.dict(m.os.environ,{'CC_DEMO_PASSWORD':'test-password'}):
     auth='Basic '+b64encode(b'admin:test-password').decode()
     conn=HTTPConnection(*server.server_address,timeout=2)
     try:
      conn.request('POST','/control',m.json.dumps({'action':'apply','symbol':'BTCUSDT','leverage':3}),
                   {'Authorization':auth,'Content-Type':'application/json'})
      response=conn.getresponse();response.read()
      self.assertEqual(response.status,400)
     finally: conn.close()
   finally:
    server.shutdown();thread.join()


 def test_paper_pnl_long_and_short_are_net_of_estimated_fees_and_slippage(self):
  long_position=dict(entry=100.,direction=1,notional=100.)
  short_position=dict(entry=100.,direction=-1,notional=100.)
  long_gross,long_costs=m.paper_pnl(long_position,101.)
  short_gross,short_costs=m.paper_pnl(short_position,99.)
  self.assertAlmostEqual(long_gross,1.)
  self.assertAlmostEqual(short_gross,1.)
  self.assertGreater(long_costs,0.)
  self.assertGreater(short_costs,0.)
  self.assertAlmostEqual(long_gross-long_costs,1.-long_costs)
  self.assertAlmostEqual(short_gross-short_costs,1.-short_costs)

 def test_paper_pnl_flat_price_still_charges_round_trip_costs(self):
  position=dict(entry=100.,direction=1,notional=100.)
  gross,costs=m.paper_pnl(position,100.)
  self.assertAlmostEqual(gross,0.)
  self.assertGreater(costs,0.)
  self.assertAlmostEqual(gross-costs,-costs)

 def test_close_trade_net_pnl_matches_gross_less_recorded_costs(self):
  self.position()
  m.tick(105.)
  trade=m.S['trades'][-1]
  self.assertAlmostEqual(trade['pnl'],round(trade['gross_pnl']-trade['estimated_costs'],4))
  self.assertAlmostEqual(m.S['balance'],1000.+trade['pnl'],places=4)


if __name__=='__main__':unittest.main()

from unittest.mock import patch
from cc_binance_demo_client import BinanceDemoClient, BinanceDemoError, BASE_URL

class BinanceDemoClientTests(unittest.TestCase):
 def test_demo_host_is_fixed(self):
  client=BinanceDemoClient('demo-key','demo-secret')
  with patch('cc_binance_demo_client.urlopen') as open_url:
   open_url.return_value.__enter__.return_value.read.return_value=b'{"canTrade":true}'
   self.assertEqual(client.account(),{'canTrade':True})
   request=open_url.call_args.args[0]
   self.assertTrue(request.full_url.startswith(BASE_URL+'/fapi/v2/account?'))
   self.assertEqual(request.get_header('X-mbx-apikey'),'demo-key')
 def test_test_order_uses_non_matching_endpoint(self):
  client=BinanceDemoClient('demo-key','demo-secret')
  with patch('cc_binance_demo_client.urlopen') as open_url:
   open_url.return_value.__enter__.return_value.read.return_value=b'{}'
   self.assertEqual(client.test_order('SOLUSDT','BUY','0.01'),{})
   request=open_url.call_args.args[0]
   self.assertEqual(request.get_method(),'POST')
   self.assertTrue(request.full_url.startswith(BASE_URL+'/fapi/v1/order/test?'))
 def test_rejects_unsupported_symbol_side_and_quantity(self):
  client=BinanceDemoClient('demo-key','demo-secret')
  for args in [('BTCUSDT','BUY','0.01'),('SOLUSDT','HOLD','0.01'),('SOLUSDT','BUY','0')]:
   with self.assertRaises(BinanceDemoError): client.test_order(*args)
 def test_requires_credentials(self):
  with patch.dict('os.environ',{},clear=True):
   with self.assertRaises(BinanceDemoError): BinanceDemoClient()

 def test_emergency_close_uses_exchange_reported_position_not_requested_size(self):
  client=BinanceDemoClient('demo-key','demo-secret')
  client._signed_request=Mock(side_effect=[
   [{'symbol':'SOLUSDT','positionAmt':'0.037'}],
   {'orderId':123},
   {'orderId':124},
   [{'symbol':'SOLUSDT','positionAmt':'0'}],
  ])
  client._public_get=Mock(return_value={'symbols':[{
   'symbol':'SOLUSDT','filters':[{'filterType':'LOT_SIZE','stepSize':'0.001'}]
  }]})
  client._emergency_close_actual_position('SOLUSDT')
  calls=client._signed_request.call_args_list
  self.assertEqual(calls[1].args[0],'DELETE')
  self.assertEqual(calls[2].args[1],'/fapi/v1/order')
  self.assertEqual(calls[2].args[2]['quantity'],'0.037')
  self.assertEqual(calls[2].args[2]['side'],'SELL')
  self.assertEqual(calls[2].args[2]['reduceOnly'],'true')
